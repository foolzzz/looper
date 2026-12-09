"""Release-branch gate: a pass means the history was on main first, or main approved it.

Each hostile shape is built in a temporary repository. The gate is only asked
to classify that repository; nothing here pushes a tag or runs a workflow.
"""

import io
import os
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
TAG = "v1.2.3"
MAIN_REF = "refs/remotes/origin/main"
RELEASE_REF = "refs/remotes/origin/release/1.2.3"
TAG_REF = f"refs/tags/{TAG}"
MANIFEST = f"docs/releases/approvals/{TAG}.toml"


def git(repo, *args, check=True):
    result = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=Gate Test",
            "-c", "user.email=gate@example.com",
            "-c", "commit.gpgsign=false",
            "-c", "advice.detachedHead=false",
            *args,
        ],
        capture_output=True, text=True, check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_MERGE_AUTOEDIT": "no"},
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {args}\n{result.stdout}\n{result.stderr}")
    return result


def run_gate(repo, trusted, summary=None):
    from scripts.release.release_branch_check import main as gate_main

    if summary is not None:
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
    else:
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = gate_main([
            "--repository", str(repo),
            "--tag", TAG,
            "--trusted-revision", trusted,
        ])
    return code, buffer.getvalue()


def patch_id(repo, sha):
    show = git(repo, "show", "--format=", sha)
    result = subprocess.run(
        ["git", "-C", str(repo), "patch-id", "--stable"],
        input=show.stdout, capture_output=True, text=True, check=True,
    )
    return result.stdout.split()[0]


class Repo:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True)
        git(self.path, "init", "-q", "-b", "main")
        self.write("product.py", 'value = "alpha"\n')
        self.base = self.commit("base")

    def head(self):
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def write(self, name, text):
        file = self.path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def commit(self, message, executable=()):
        git(self.path, "add", "-A")
        for name in executable:
            git(self.path, "update-index", "--chmod=+x", "--", name)
        git(self.path, "commit", "-qm", message)
        return self.head()

    def checkout(self, rev, branch=None):
        if branch is None:
            git(self.path, "checkout", "-q", "--detach", rev)
        else:
            git(self.path, "checkout", "-q", "-b", branch, rev)

    def publish(self, tip, tag_at, main):
        git(self.path, "update-ref", MAIN_REF, main)
        git(self.path, "update-ref", RELEASE_REF, tip)
        git(self.path, "update-ref", TAG_REF, tag_at)

    def ancestor(self, older, newer):
        return git(self.path, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def _versions(repo, pyproject, init):
    repo.write("pyproject.toml", f'version = "{pyproject}"\n')
    repo.write("looper/__init__.py", f'__version__ = "{init}"\n')


def _approval(release, source, klass, reason):
    source_line = f'source_commit = "{source}"\n' if source else ""
    return (
        "[[entry]]\n"
        f'release_commit = "{release}"\n'
        f"{source_line}"
        f'class = "{klass}"\n'
        f'reason = "{reason}"\n'
    )


def _refused(code, output):
    assert code == 1
    assert "verdict: refused" in output
    assert "verdict: passed" not in output


def test_exact_cherry_pick_passes_and_records_the_main_sha(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "from-main"\n')
    source = repo.commit("fix the value")
    repo.checkout(repo.base, branch="release")
    git(repo.path, "cherry-pick", "-x", source)
    tip = repo.head()
    repo.publish(tip, tip, source)
    summary = tmp_path / "summary.txt"
    code, output = run_gate(repo.path, source, summary)
    assert code == 0
    assert "verdict: passed" in output
    assert "verdict: refused" not in output
    assert f"main: {source}" in output
    assert "manifest_blob: absent" in output
    assert f"commit {tip} EXACT_CHERRY_PICK" in output
    assert summary.read_text(encoding="utf-8") == output


def test_version_value_change_passes(tmp_path):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.0.0", "1.0.0")
    parent = repo.commit("versions")
    repo.checkout(parent, branch="release")
    _versions(repo, "1.0.1", "1.0.1")
    tip = repo.commit("bump version")
    repo.publish(tip, tip, parent)
    code, output = run_gate(repo.path, parent)
    assert code == 0 and f"commit {tip} VERSION_METADATA_ONLY" in output


def test_trailer_pointing_at_a_real_ancestor_with_a_different_change_is_refused(tmp_path):
    """The -x line and Conflict-Adjusted-From name a real main commit; the change is a different one."""
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "from-main"\n')
    source = repo.commit("fix the value")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "not-the-main-change"\n')
    tip = repo.commit(
        "unrelated edit\n\n"
        f"(cherry picked from commit {source})\n"
        f"Conflict-Adjusted-From: {source}\n"
    )
    assert repo.ancestor(source, source)
    repo.publish(tip, tip, source)
    code, output = run_gate(repo.path, source)
    _refused(code, output)
    assert "EXACT_CHERRY_PICK" not in output
    assert "VERSION_METADATA_ONLY" not in output


def test_merge_commit_with_content_in_neither_parent_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "right"\n')
    right = repo.commit("set right on main")
    repo.write("product.py", 'value = "left"\n')
    left = repo.commit("set left on main")
    repo.checkout(repo.base, branch="release")
    git(repo.path, "cherry-pick", "-x", right)
    cherry = repo.head()
    conflict = git(repo.path, "merge", "--no-commit", left, check=False)
    assert conflict.returncode != 0
    repo.write("product.py", 'value = "neither"\n')
    git(repo.path, "add", "product.py")
    merge = repo.commit("resolve with content from neither parent")
    parents = git(repo.path, "rev-list", "--parents", "-n", "1", merge).stdout.split()
    assert len(parents) == 3
    for parent in parents[1:]:
        blob = git(repo.path, "show", f"{parent}:product.py").stdout
        assert "neither" not in blob
    repo.publish(merge, merge, left)
    code, output = run_gate(repo.path, left)
    _refused(code, output)
    assert f"commit {cherry} EXACT_CHERRY_PICK" in output
    assert f"commit {merge} " in output
    assert "EXACT_CHERRY_PICK" not in output.split(f"commit {merge} ", 1)[1].splitlines()[0]


def test_clean_merge_passes_when_every_entry_matches_a_parent(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "from-main"\n')
    main = repo.commit("main edit")
    repo.checkout(repo.base, branch="release")
    git(repo.path, "merge", "--no-ff", "--no-edit", main)
    merge = repo.head()
    repo.publish(merge, merge, main)
    code, output = run_gate(repo.path, main)
    assert code == 0 and f"commit {merge} clean-merge" in output


@pytest.mark.parametrize(
    ("shared_file", "approved"),
    [(True, False), (True, True), (False, False)],
    ids=["shared-unapproved", "shared-approved", "one-parent"],
)
def test_merge_deletion_requires_approval_only_if_novel(tmp_path, shared_file, approved):
    repo = Repo(tmp_path / "repo")
    if shared_file:
        repo.write("removed.txt", "shared\n")
        repo.commit("track the file before branching")
    parent = repo.head()
    if shared_file:
        git(repo.path, "commit", "--allow-empty", "-qm", "advance main")
        main = repo.head()
    else:
        repo.write("removed.txt", "main\n")
        main = repo.commit("add the file only on main")
    repo.checkout(parent, branch="release")
    git(repo.path, "merge", "--no-ff", "--no-commit", main)
    git(repo.path, "rm", "-f", "removed.txt")
    merge = repo.commit("merge main and omit the file")
    if approved:
        repo.checkout(main)
        repo.write(MANIFEST, _approval(merge, None, "merge", "remove a retired file"))
        main = repo.commit("record merge approval")
    repo.publish(merge, merge, main)
    code, output = run_gate(repo.path, main)
    if approved:
        assert code == 0 and f"commit {merge} approved merge" in output
    elif shared_file:
        _refused(code, output)
        assert f"commit {merge} " in output and "removed.txt" in output
    else:
        assert code == 0
        assert output == (
            f"main: {main}\nmanifest_blob: absent\ntrusted_revision: {main}\n"
            f"commit {merge} clean-merge\nverdict: passed\n"
        )


def test_same_patch_id_with_different_content_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "hello"\n')
    source = repo.commit("set hello")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "hell o"\n')
    tip = repo.commit(f"whitespace differs\n\n(cherry picked from commit {source})\n")
    assert patch_id(repo.path, source) == patch_id(repo.path, tip)
    assert git(repo.path, "rev-parse", f"{source}^{{tree}}").stdout.strip() != git(
        repo.path, "rev-parse", f"{tip}^{{tree}}"
    ).stdout.strip()
    repo.publish(tip, tip, source)
    code, output = run_gate(repo.path, source)
    _refused(code, output)
    assert "EXACT_CHERRY_PICK" not in output


def test_replay_that_does_not_apply_is_not_version_metadata(tmp_path):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.0.0", "1.0.0")
    repo.write("product.py", 'print("x")\n')
    base = repo.commit("base with versions")
    repo.write("product.py", 'print("main")\n')
    source = repo.commit("main edit")
    repo.checkout(base, branch="release")
    repo.write("product.py", 'print("release")\n')
    parent = repo.commit("release edit")
    _versions(repo, "1.0.1", "1.0.1")
    tip = repo.commit(f"bump only\n\n(cherry picked from commit {source})\n")
    names = git(repo.path, "diff-tree", "--no-commit-id", "--name-only", "-r", parent, tip).stdout
    assert set(names.splitlines()) == {"pyproject.toml", "looper/__init__.py"}
    repo.publish(tip, tip, source)
    code, output = run_gate(repo.path, source)
    _refused(code, output)
    assert "VERSION_METADATA_ONLY" not in output
    assert "EXACT_CHERRY_PICK" not in output


def test_cherry_pick_of_a_merge_source_is_not_exact(tmp_path):
    """A merge has no single patch. The gate does not pick a mainline parent."""
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="side")
    repo.write("notes.txt", "side\n")
    side = repo.commit("side note")
    git(repo.path, "checkout", "-q", "main")
    git(repo.path, "merge", "--no-ff", "--no-edit", side)
    merge = repo.head()
    assert len(git(repo.path, "rev-list", "--parents", "-n", "1", merge).stdout.split()) == 3
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "copied"\n')
    tip = repo.commit(f"claims the merge\n\n(cherry picked from commit {merge})\n")
    repo.publish(tip, tip, merge)
    code, output = run_gate(repo.path, merge)
    _refused(code, output)
    assert "EXACT_CHERRY_PICK" not in output


def test_mode_change_with_a_version_bump_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.0.0", "1.0.0")
    parent = repo.commit("versions")
    repo.checkout(parent, branch="release")
    _versions(repo, "1.0.1", "1.0.1")
    tip = repo.commit("bump version and mode", executable=("pyproject.toml",))
    raw = git(repo.path, "diff-tree", "-r", "--raw", parent, tip).stdout
    assert "100755" in raw
    repo.publish(tip, tip, parent)
    code, output = run_gate(repo.path, parent)
    _refused(code, output)
    assert "VERSION_METADATA_ONLY" not in output


def test_added_removed_other_path_or_type_change_is_not_version_metadata(tmp_path):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.0.0", "1.0.0")
    parent = repo.commit("versions")
    repo.checkout(parent, branch="release")
    _versions(repo, "1.0.1", "1.0.1")
    repo.write("notes.txt", "extra\n")
    tip = repo.commit("bump and add a file")
    repo.publish(tip, tip, parent)
    code, output = run_gate(repo.path, parent)
    _refused(code, output)


def test_release_only_commit_is_refused_after_merge_back(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "only-release"\n')
    bad = repo.commit("fix only on the release branch")
    repo.publish(bad, bad, repo.base)
    code, output = run_gate(repo.path, repo.base)
    _refused(code, output)
    git(repo.path, "checkout", "-q", "main")
    git(repo.path, "merge", "--no-ff", "--no-edit", bad)
    merged = repo.head()
    assert repo.ancestor(bad, merged)
    repo.publish(bad, bad, merged)
    code, output = run_gate(repo.path, merged)
    _refused(code, output)
    assert f"commit {bad} " in output
    assert f"main: {merged}" in output
    assert "manifest_blob:" in output


def test_commit_added_after_the_tag_is_classified(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "from-main"\n')
    source = repo.commit("fix the value")
    repo.checkout(repo.base, branch="release")
    git(repo.path, "cherry-pick", "-x", source)
    tagged = repo.head()
    repo.write("product.py", 'value = "after-the-tag"\n')
    bad = repo.commit("commit after the tag")
    git(repo.path, "revert", "--no-edit", bad)
    tip = repo.head()
    assert git(repo.path, "rev-parse", f"{tagged}^{{tree}}").stdout.strip() == git(
        repo.path, "rev-parse", f"{tip}^{{tree}}"
    ).stdout.strip()
    repo.publish(tip, tagged, source)
    code, output = run_gate(repo.path, source)
    _refused(code, output)
    assert f"commit {bad} " in output
    assert f"commit {tagged} EXACT_CHERRY_PICK" in output


def test_tag_named_origin_main_cannot_shadow_the_remote_tracking_ref(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "only-release"\n')
    bad = repo.commit("fix only on the release branch")
    repo.publish(bad, bad, repo.base)
    git(repo.path, "update-ref", "refs/tags/origin/main", bad)
    assert git(repo.path, "rev-parse", "origin/main").stdout.strip() == bad
    assert git(repo.path, "rev-parse", MAIN_REF).stdout.strip() == repo.base
    code, output = run_gate(repo.path, repo.base)
    _refused(code, output)
    assert f"main: {repo.base}" in output


def test_conflict_adjusted_entry_merged_on_main_passes(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", 'value = "from-main"\n')
    source = repo.commit("fix the value")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "adjusted"\n')
    tip = repo.commit(f"adjusted\n\n(cherry picked from commit {source})\n")
    repo.checkout(source)
    repo.write(MANIFEST, _approval(tip, source, "conflict_adjusted", "kept the release wording"))
    main = repo.commit("record the approval on main")
    repo.publish(tip, tip, main)
    code, output = run_gate(repo.path, main)
    blob = git(repo.path, "rev-parse", f"{main}:{MANIFEST}").stdout.strip()
    assert code == 0
    assert f"commit {tip} approved conflict_adjusted" in output
    assert f"main: {main}" in output
    assert f"manifest_blob: {blob}" in output


def test_manifest_audit_reports_the_trusted_blob(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", "release only\n")
    tip = repo.commit("release edit")
    repo.checkout(repo.base)
    approval = _approval(tip, None, "conflict_adjusted", "release edit approved")
    repo.write(MANIFEST, approval)
    trusted = repo.commit("approve the release edit")
    repo.write(MANIFEST, "# Main annotation\n" + approval)
    main = repo.commit("annotate the manifest")
    repo.publish(tip, tip, main)
    code, output = run_gate(repo.path, trusted)
    assert code == 0
    blob = git(repo.path, "rev-parse", f"{trusted}:{MANIFEST}").stdout.strip()
    assert f"manifest_blob: {blob}" in output
    assert f"commit {tip} approved conflict_adjusted" in output


@pytest.mark.parametrize(
    "difference", ["comment-only", "class", "reason", "source", "late", "malformed", "matching"],
)
def test_trusted_approval_must_match_structured_entry_at_main_baseline(tmp_path, difference):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", "release only\n")
    tip = repo.commit("release edit")
    repo.checkout(repo.base, branch="prior-main")
    approval = _approval(tip, None, "conflict_adjusted", "approved release edit")
    prior = {
        "comment-only": f"# Mention {tip} without approving it\n",
        "class": _approval(tip, None, "merge", "approved release edit"),
        "reason": _approval(tip, None, "conflict_adjusted", "different reason"),
        "source": _approval(tip, repo.base, "conflict_adjusted", "approved release edit"),
        "late": "",
        "malformed": "[[entry]\n",
        "matching": "# Original annotation\n" + approval,
    }[difference]
    repo.write(MANIFEST, prior)
    repo.commit("prepare earlier manifest")
    git(repo.path, "merge", "--no-ff", "--no-edit", tip)
    repo.write(MANIFEST, approval)
    main = repo.commit("record the trusted manifest")
    repo.publish(tip, tip, main)
    code, output = run_gate(repo.path, main)
    if difference == "matching":
        assert code == 0 and f"commit {tip} approved conflict_adjusted" in output
    else:
        _refused(code, output)
        assert f"commit {tip} approved" not in output


def test_approval_carried_only_by_the_release_commit_does_not_count(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "only-release"\n')
    bad = repo.commit("fix only on the release branch")
    repo.write(MANIFEST, _approval(bad, None, "conflict_adjusted", "approved on the release branch"))
    tip = repo.commit("carry the approval on the release branch")
    repo.publish(tip, tip, repo.base)
    code, output = run_gate(repo.path, tip)
    _refused(code, output)
    assert "approved" not in output


def test_malformed_manifest_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.write(MANIFEST, "[[entry]\n")
    main = repo.commit("broken manifest")
    repo.publish(main, main, main)
    code, output = run_gate(repo.path, main)
    _refused(code, output)
    assert "manifest parse failure" in output


def test_unknown_manifest_field_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.0.0", "1.0.0")
    parent = repo.commit("versions")
    repo.checkout(parent, branch="release")
    _versions(repo, "1.0.1", "1.0.1")
    tip = repo.commit("bump version")
    repo.checkout(parent)
    text = _approval(tip, None, "conflict_adjusted", "not needed for a version bump")
    repo.write(MANIFEST, text + 'note = "ignore me"\n')
    main = repo.commit("manifest with an unknown field")
    repo.publish(tip, tip, main)
    code, output = run_gate(repo.path, main)
    _refused(code, output)
    assert "unknown field" in output


def test_short_sha_in_manifest_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    short = "a" * 39
    repo.write(MANIFEST, _approval(short, None, "conflict_adjusted", "short sha"))
    main = repo.commit("short sha")
    repo.publish(main, main, main)
    code, output = run_gate(repo.path, main)
    _refused(code, output)
    assert "not 40 hex characters" in output


def test_class_outside_the_enum_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    sha = "b" * 40
    repo.write(MANIFEST, _approval(sha, None, "cherry_pick", "not an enum value"))
    main = repo.commit("bad class")
    repo.publish(main, main, main)
    code, output = run_gate(repo.path, main)
    _refused(code, output)
    assert "class outside the enum" in output


def test_missing_manifest_is_refused(tmp_path):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="release")
    repo.write("product.py", 'value = "only-release"\n')
    bad = repo.commit("fix only on the release branch")
    repo.publish(bad, bad, repo.base)
    assert not (repo.path / MANIFEST).exists()
    code, output = run_gate(repo.path, repo.base)
    _refused(code, output)
    assert "missing manifest" in output
    assert "manifest_blob: absent" in output


def test_shallow_history_is_refused(tmp_path):
    origin = Repo(tmp_path / "origin")
    origin.publish(origin.base, origin.base, origin.base)
    clone = tmp_path / "shallow"
    git(origin.path, "clone", "--depth", "1", "--no-local", f"file://{origin.path}", str(clone))
    assert git(clone, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    head = git(clone, "rev-parse", "HEAD").stdout.strip()
    git(clone, "update-ref", TAG_REF, head)
    git(clone, "update-ref", MAIN_REF, head)
    code, output = run_gate(clone, head)
    assert code == 2
    assert "verdict: refused" in output
    assert "verdict: passed" not in output
    assert "unvouchable history" in output


def test_missing_main_ref_is_refused_instead_of_an_empty_pass(tmp_path):
    repo = Repo(tmp_path / "repo")
    git(repo.path, "update-ref", TAG_REF, repo.base)
    code, output = run_gate(repo.path, repo.base)
    assert code == 2
    assert "unvouchable history" in output
    assert "verdict: refused" in output
    assert "verdict: passed" not in output
    assert "main: absent" in output


@pytest.mark.parametrize("tag_on_main", [False, True])
def test_missing_release_ref_is_unvouchable(tmp_path, tag_on_main):
    repo = Repo(tmp_path / "repo")
    repo.write("product.py", "release edit\n")
    tip = repo.commit("release edit")
    git(repo.path, "update-ref", MAIN_REF, repo.base)
    git(repo.path, "update-ref", TAG_REF, repo.base if tag_on_main else tip)
    code, output = run_gate(repo.path, repo.base)
    assert code == 2
    assert RELEASE_REF in output and "verdict: refused" in output


@pytest.mark.parametrize("tip_on_main", [False, True])
def test_first_parent_tag_history_is_unvouchable(tmp_path, tip_on_main):
    repo = Repo(tmp_path / "repo")
    _versions(repo, "1.2.2", "1.2.2")
    repo.commit("track the version metadata")
    repo.write("product.py", "release edit\n")
    tagged = repo.commit("release edit fast-forwarded to main")
    repo.checkout(tagged, branch="release")
    tip = tagged
    if not tip_on_main:
        _versions(repo, "1.2.3", "1.2.3")
        tip = repo.commit("add a post-tag commit")
    repo.publish(tip, tagged, tagged)
    code, output = run_gate(repo.path, tagged)
    assert code == 2
    assert "fast-forward" in output and "verdict: refused" in output


@pytest.mark.parametrize("approved", [False, True], ids=["replay", "approval"])
def test_source_reaching_main_after_merge_back_does_not_count(tmp_path, approved):
    repo = Repo(tmp_path / "repo")
    repo.checkout(repo.base, branch="source")
    repo.write("product.py", "same change\n")
    source = repo.commit("source edit")
    repo.checkout(repo.base, branch="release")
    git(repo.path, "cherry-pick", "-x", source)
    tip = repo.head()
    repo.checkout(repo.base, branch="prior-main")
    if approved:
        repo.write(MANIFEST, _approval(tip, source, "conflict_adjusted", "approve release edit"))
        repo.commit("record approval before merge-back")
    git(repo.path, "merge", "--no-ff", "--no-edit", tip)
    git(repo.path, "merge", "--no-ff", "--no-edit", source)
    main = repo.head()
    repo.publish(tip, tip, main)
    code, output = run_gate(repo.path, main)
    _refused(code, output)
    assert "EXACT_CHERRY_PICK" not in output and f"commit {tip} approved" not in output


def test_workflow_reads_the_gate_from_the_workflow_revision():
    document = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    text = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert 'git merge-base --is-ancestor "$TAG" origin/main' not in text
    wheel = next(step for step in document["jobs"]["release"]["steps"] if step.get("name") == "Check the tag")
    prepare = next(step for step in document["jobs"]["prepare"]["steps"] if step.get("name") == "Check the tag")
    assert "|| true" not in wheel["run"]
    assert "|| true" not in prepare["run"]
    for run in (wheel["run"], prepare["run"]):
        assert "python release-tools/scripts/release/release_branch_check.py" in run
        assert "python scripts/release/release_branch_check.py" not in run
        assert '--trusted-revision "${{ github.workflow_sha }}"' in run
        assert "contents: write" not in run
    assert document["jobs"]["prepare"]["permissions"]["contents"] == "read"
    assert "release_tag_dispatch" not in text[text.find("release_branch_check"):]


@pytest.mark.parametrize("job", ["release", "prepare"])
def test_tag_check_still_stops_on_an_unexpected_commit(job):
    document = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    check = next(step for step in document["jobs"][job]["steps"] if step.get("name") == "Check the tag")
    script = 'git() { [ "$1" = rev-parse ] && echo wrong-commit; }\n' + check["run"]
    result = subprocess.run(
        ["bash", "-c", script],
        env={"TAG": TAG, "EXPECTED_COMMIT": "a" * 40},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert "expected release commit" in result.stdout
