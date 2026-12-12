"""Component manifests and the upgrade decision's observable safety branches."""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from looper.components import (
    Manifest,
    check_coverage,
    manifest_from_directory,
    manifest_from_git,
    manifest_from_wheel,
    record_web_source,
    runtime_fingerprint,
)
from looper.upgrade import Keeper, UpgradeKind, decide


ROOT = Path(__file__).resolve().parents[1]


def _manifest(*, changed: tuple[str, ...] = (), adoption_change: bool = False,
              protocols: tuple[str, ...] = ()) -> Manifest:
    return Manifest(
        version="1.0.0", loaded_at="2026-10-30T00:00:00+00:00",
        components={name: "b" * 64 if name in changed else "a" * 64
                    for name in ("web", "control_plane", "keeper", "runners")},
        adoption={"run_manifest_version": 1 if adoption_change else 0,
                  "work_contract": "c" * 64, "review_contract": "d" * 64,
                  "seat_tools": {"worker": "e" * 64, "reviewer": "f" * 64},
                  "keeper_protocols": list(protocols)},
        verification={},
    )


@pytest.mark.parametrize(
    ("changed", "keeper_mode", "protocols", "keepers", "adoption_change", "expected"),
    [
        ((), False, (), (), False, UpgradeKind.NOOP),
        (("web",), False, (), (), False, UpgradeKind.WEB_ONLY),
        (("control_plane",), False, (), (), False, UpgradeKind.FULL),
        (("web", "control_plane"), False, (), (), False, UpgradeKind.FULL),
        (("control_plane",), True, (), (("1.0",),), False, UpgradeKind.FULL),
        (("control_plane",), True, ("1.0",), (("1.0",),), True, UpgradeKind.FULL),
        ((), True, (), (), True, UpgradeKind.FULL),
        (("control_plane",), True, ("1.0",), (("1.0",),), False, UpgradeKind.CONTROL_PLANE),
        (("keeper", "control_plane"), False, (), (), False, UpgradeKind.FULL),
        (("keeper", "control_plane"), True, (), (), False, UpgradeKind.CONTROL_PLANE),
        (("runners", "control_plane"), False, (), (), False, UpgradeKind.FULL),
        (("control_plane",), True, ("1.0",), (("1.0", "1.1"),), False, UpgradeKind.CONTROL_PLANE),
        (("control_plane",), True, ("1.0",), (("2.0",),), False, UpgradeKind.FULL),
        (("control_plane",), True, ("1.0",), (("1.0",), ("2.0",)), False, UpgradeKind.FULL),
    ],
    ids=["unchanged", "web-only", "keeper-off", "web-and-control-plane", "protocol-mismatch",
         "adoption-mismatch", "adoption-only-mismatch", "adoptable", "keeper-full-overlap", "keeper-compatible",
         "runners-full-overlap", "keeper-protocol-overlap", "keeper-protocol-no-overlap", "one-unsupported-keeper"],
)
def test_upgrade_decision_branches(changed, keeper_mode, protocols, keepers, adoption_change, expected):
    running = _manifest(protocols=protocols)
    target = _manifest(changed=changed, protocols=protocols, adoption_change=adoption_change)

    plan = decide(target, running, [Keeper(protocols=versions) for versions in keepers], keeper_mode)

    assert plan.kind is expected
    assert set(plan.changed_components) == set(changed)
    assert plan.reasons and all(isinstance(reason, str) and reason for reason in plan.reasons)


def test_unsupported_keeper_reason_lists_only_incompatible_keepers():
    running = _manifest(protocols=("1.0",))
    target = _manifest(changed=("control_plane",), protocols=("1.0",))

    plan = decide(target, running, [Keeper(("1.0", "1.1")), Keeper(("2.0", "2.1"))], keeper_mode=True)

    assert plan.kind is UpgradeKind.FULL
    assert plan.reasons == ("Target does not support live keeper protocols: 2.0, 2.1",)


def test_manifest_round_trip_preserves_all_fingerprints():
    manifest = _manifest(protocols=("1.0",))
    assert Manifest.from_dict(manifest.to_dict()) == manifest


@pytest.mark.parametrize("tracked", [False, True], ids=["generated-lock", "distributed-lock"])
def test_runtime_fingerprint_with_an_isolated_path(component_tree, tmp_path, monkeypatch, tracked):
    before = runtime_fingerprint(component_tree)
    (component_tree / "uv.lock").write_text("version = 1\n")
    if tracked:
        _git(component_tree, "add", "uv.lock")
    expected = runtime_fingerprint(component_tree)
    assert (expected != before) is tracked
    empty_bin = tmp_path / "bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    assert runtime_fingerprint(component_tree) == expected


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


@pytest.fixture
def component_tree(tmp_path: Path) -> Path:
    """A complete package for the target's isolated contract-schema probe."""
    root = tmp_path / "source"
    root.mkdir()
    sources = [ROOT / "looper/components.toml", *(ROOT / "looper").rglob("*.py")]
    for source in sources:
        target = root / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    files = {
        "looper/__init__.py": '__version__ = "1.0.0"\n',
        "docs/guide.md": "Ignored documentation\n",
        "pyproject.toml": '[project]\ndependencies = ["httpx>=0.27,<1"]\nrequires-python = ">=3.11"\n',
    }
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Component test")
    _git(root, "config", "user.email", "component-test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "looper", "docs", "pyproject.toml")
    _git(root, "commit", "-q", "-m", "component fixture")
    return root


def test_same_files_have_equal_git_wheel_and_directory_fingerprints(component_tree: Path, tmp_path: Path):
    wheel = tmp_path / "looper-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path in sorted((component_tree / "looper").rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(component_tree).as_posix())
        archive.writestr("looper-1.0.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: looper\nVersion: 1.0.0\n")
        archive.writestr("looper/.runtime-fingerprint", runtime_fingerprint(component_tree))

    git = manifest_from_git(component_tree, "HEAD")
    installed = manifest_from_directory(component_tree)
    packaged = manifest_from_wheel(wheel)

    assert git.components == installed.components == packaged.components
    assert git.adoption == installed.adoption == packaged.adoption
    assert git.version == installed.version == packaged.version == "1.0.0"
    assert len(git.components["control_plane"]) == 64
    assert git.adoption["run_manifest_version"] == 1
    assert git.adoption["keeper_protocols"] == ["1.0"]


def test_git_manifest_reads_the_requested_tree_without_checkout(component_tree: Path):
    original = manifest_from_git(component_tree, "HEAD")
    planner = component_tree / "looper/agents/tiers/planner.py"
    planner.write_text(planner.read_text() + "\n# committed target\n")
    _git(component_tree, "add", "looper/agents/tiers/planner.py")
    _git(component_tree, "commit", "-q", "-m", "target planner")
    # The working tree deliberately differs from both commits.
    uncommitted = "raise RuntimeError('planning must not execute target services')\n"
    planner.write_text(uncommitted)

    assert manifest_from_git(component_tree, "HEAD~1").components == original.components
    target = manifest_from_git(component_tree, "HEAD")
    assert target.components["control_plane"] != original.components["control_plane"]
    assert target.components != manifest_from_directory(component_tree).components
    assert planner.read_text() == uncommitted


def test_web_build_verification_is_separate_and_matches_wheel_assets(component_tree: Path, tmp_path: Path):
    source = component_tree / "web/src/App.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("export default 'dashboard';\n")
    built = component_tree / "web/dist/index.html"
    built.parent.mkdir(parents=True)
    built.write_text("<html>dashboard</html>\n")
    _git(component_tree, "add", "web")
    record_web_source(component_tree, built.parent)
    _git(component_tree, "add", "web")
    _git(component_tree, "commit", "-q", "-m", "dashboard fixture")
    target = manifest_from_git(component_tree, "HEAD")

    wheel = tmp_path / "dashboard.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path in (component_tree / "looper").rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(component_tree).as_posix())
        archive.write(built, "looper/web/dashboard/index.html")
        archive.write(built.parent / ".source-fingerprint", "looper/web/dashboard/.source-fingerprint")
        archive.writestr("looper/.runtime-fingerprint", runtime_fingerprint(component_tree))
    packaged = manifest_from_wheel(wheel)
    assert target.verification["web"] == packaged.verification["web"]
    assert target.components["web"] == packaged.components["web"]
    assert decide(target, packaged, [], False).kind is UpgradeKind.NOOP
    assert target.components["web"] != target.verification["web"]

    # Rebuilding assets must not change the source-based upgrade plan.
    built.write_text("<html>rebuilt dashboard</html>\n")
    rebuilt = manifest_from_directory(component_tree)
    assert target.components["web"] == rebuilt.components["web"]
    assert target.verification["web"] != rebuilt.verification["web"]
    assert target.components["control_plane"] == packaged.components["control_plane"]


def test_checkout_fingerprints_ignore_files_outside_the_git_index(component_tree: Path):
    source = component_tree / "web/src/App.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("export default 'dashboard';\n")
    dist = component_tree / "web/dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>dashboard</html>")
    (component_tree / ".gitignore").write_text(".DS_Store\n*.pyc\n*.local\n*.log\nweb/dist/\n")
    _git(component_tree, "add", "web/src", ".gitignore")
    _git(component_tree, "commit", "-q", "-m", "tracked dashboard sources")
    expected = manifest_from_git(component_tree, "HEAD")
    before = record_web_source(component_tree, dist)
    for relative in ("web/src/.DS_Store", "web/src/x.pyc", "web/public/dev.local",
                     "web/public/dev.log", "web/src/untracked.ts", "looper/dev.local"):
        path = component_tree / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("local artifact")

    assert record_web_source(component_tree, dist) == before == expected.components["web"]
    actual = manifest_from_directory(component_tree)
    assert actual.components == expected.components
    assert actual.verification["web"] != expected.verification["web"]
    source.write_text("export default 'updated dashboard';\n")
    assert record_web_source(component_tree, dist) != before


@pytest.mark.parametrize("runtime_record", [True, False], ids=["runtime-record", "legacy-wheel"])
def test_installed_fingerprints_use_the_wheels_file_list(component_tree: Path, tmp_path: Path, runtime_record):
    installed = tmp_path / "site-packages"
    shutil.copytree(component_tree / "looper", installed / "looper")
    if runtime_record:
        (installed / "looper/.runtime-fingerprint").write_text(runtime_fingerprint(component_tree))
    files = [path.relative_to(installed).as_posix()
             for path in (installed / "looper").rglob("*") if path.is_file()]
    wheel = tmp_path / "looper.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name in files:
            archive.write(installed / name, name)
    metadata = installed / "looper-1.0.0.dist-info"
    metadata.mkdir()
    (metadata / "RECORD").write_text("".join(f"{name},,\n" for name in files))
    expected = manifest_from_wheel(wheel)
    if runtime_record:
        assert expected.components == manifest_from_git(component_tree, "HEAD").components
    assert manifest_from_directory(installed).components == expected.components
    (installed / "pyproject.toml").write_text('[project]\ndependencies = ["unrelated-package"]\n')
    (installed / "uv.lock").write_text("unrelated lock")
    for relative in ("looper/.DS_Store", "looper/agents/x.pyc", "looper/dev.local", "looper/dev.log"):
        (installed / relative).write_text("local artifact")
    assert manifest_from_directory(installed).components == expected.components
    tracked = installed / "looper/agents/tiers/planner.py"
    tracked.write_text(tracked.read_text() + "\n# installed code changed\n")
    assert manifest_from_directory(installed).components["control_plane"] != expected.components["control_plane"]


@pytest.mark.parametrize("contract, heading", [
    ("work_contract", "Your step and its report"),
    ("review_contract", "Your review and its verdict"),
])
def test_report_contract_changes_are_detected_from_target_sources(component_tree: Path, contract: str, heading: str):
    running = manifest_from_directory(component_tree)
    source = component_tree / "looper/agents/system_prompt.py"
    text = source.read_text()
    assert heading in text
    source.write_text(text.replace(heading, heading + " (updated)", 1))
    target = manifest_from_directory(component_tree)

    assert target.adoption[contract] != running.adoption[contract]
    assert target.adoption["seat_tools"] == running.adoption["seat_tools"]
    plan = decide(target, running, [], True)
    assert plan.kind is UpgradeKind.FULL


def test_seat_tool_schema_changes_are_detected_from_target_sources(component_tree: Path):
    running = manifest_from_directory(component_tree)
    source = component_tree / "looper/agents/ops/room.py"
    text = source.read_text()
    needle = '"maximum": 120'
    assert needle in text
    source.write_text(text.replace(needle, '"maximum": 119', 1))
    target = manifest_from_directory(component_tree)

    assert target.adoption["seat_tools"]["worker"] != running.adoption["seat_tools"]["worker"]
    assert target.adoption["seat_tools"]["reviewer"] != running.adoption["seat_tools"]["reviewer"]
    assert target.adoption["work_contract"] == running.adoption["work_contract"]
    assert decide(target, running, [], True).kind is UpgradeKind.FULL


@pytest.mark.parametrize(("before", "after"), [
    ('"files": {"type": "array", "description":',
     '"files": {"type": "array", "items": {"type": "string"}, "description":'),
    ('            "peek": {"type": "boolean", "description": "Read without marking them read."},\n', ""),
], ids=["room-array-items-added", "seat-parameter-removed"])
def test_seat_tool_declaration_changes_plan_full_upgrade(component_tree: Path, before: str, after: str):
    relative = "looper/agents/ops/room.py"
    source = component_tree / relative
    current = source.read_text()
    if after:
        # Reconstruct the room array parameter's declaration before it gained an item type.
        assert current.count(after) == 1
        source.write_text(current.replace(after, before, 1))
        _git(component_tree, "add", relative)
        _git(component_tree, "commit", "-q", "-m", "room array without item types")

    running = manifest_from_git(component_tree, "HEAD")
    original = source.read_text()
    assert original.count(before) == 1
    source.write_text(original.replace(before, after, 1))
    _git(component_tree, "add", relative)
    _git(component_tree, "commit", "-q", "-m", "change a seat tool declaration")
    target = manifest_from_git(component_tree, "HEAD")

    keepers = [Keeper(tuple(running.adoption["keeper_protocols"]))]
    assert decide(target, running, keepers, keeper_mode=True).kind is UpgradeKind.FULL
    assert target.adoption != running.adoption
    for role in ("worker", "reviewer"):
        assert target.adoption["seat_tools"][role] != running.adoption["seat_tools"][role]


def test_non_tool_control_plane_change_preserves_seat_fingerprints(component_tree: Path):
    running = manifest_from_git(component_tree, "HEAD")
    relative = "looper/agents/tiers/planner.py"
    source = component_tree / relative
    source.write_text(source.read_text() + "\n# Non-tool control-plane change.\n")
    _git(component_tree, "add", relative)
    _git(component_tree, "commit", "-q", "-m", "change a non-tool source file")
    target = manifest_from_git(component_tree, "HEAD")

    assert target.adoption["seat_tools"] == running.adoption["seat_tools"]
    keepers = [Keeper(tuple(running.adoption["keeper_protocols"]))]
    assert decide(target, running, keepers, keeper_mode=True).kind is UpgradeKind.CONTROL_PLANE


@pytest.mark.parametrize("relative, expected", [
    ("docs/guide.md", UpgradeKind.NOOP),
    ("web/src/App.tsx", UpgradeKind.WEB_ONLY),
    ("web/index.html", UpgradeKind.WEB_ONLY),
    ("web/public/icon.svg", UpgradeKind.WEB_ONLY),
    ("web/package.json", UpgradeKind.WEB_ONLY),
    ("web/vite.config.ts", UpgradeKind.WEB_ONLY),
    ("web/tsconfig.app.json", UpgradeKind.WEB_ONLY),
    ("web/tailwind.config.js", UpgradeKind.WEB_ONLY),
    ("web/postcss.config.js", UpgradeKind.WEB_ONLY),
    ("pyproject.toml:dependencies", UpgradeKind.FULL),
    ("pyproject.toml:tools", UpgradeKind.NOOP),
    ("uv.lock", UpgradeKind.FULL),
    ("looper/agents/tiers/planner.py", UpgradeKind.FULL),
    ("same-version-wheel", UpgradeKind.NOOP),
])
def test_upgrade_rfc_examples_from_git_trees(component_tree: Path, relative: str, expected: UpgradeKind):
    running = manifest_from_git(component_tree, "HEAD")
    if relative == "same-version-wheel":
        source = component_tree / "web/src/App.tsx"
        source.parent.mkdir(parents=True)
        source.write_text("export default 'same wheel and git source';\n")
        dist = component_tree / "web/dist"
        dist.mkdir()
        (dist / "index.html").write_text("<html>same version</html>")
        _git(component_tree, "add", "web")
        record_web_source(component_tree, dist)
        _git(component_tree, "add", "web")
        _git(component_tree, "commit", "-q", "-m", "built dashboard")
        running = manifest_from_git(component_tree, "HEAD")
        wheel = component_tree / "looper.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            for path in (component_tree / "looper").rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(component_tree).as_posix())
            archive.writestr("looper/.runtime-fingerprint", runtime_fingerprint(component_tree))
            for path in dist.iterdir():
                archive.write(path, "looper/web/dashboard/" + path.name)
        assert decide(manifest_from_wheel(wheel), running, [], False).kind is expected
        return
    change = relative.partition(":")[2]
    relative = relative.partition(":")[0]
    target_file = component_tree / relative
    target_file.parent.mkdir(parents=True, exist_ok=True)
    if change == "dependencies":
        target_file.write_text(target_file.read_text().replace("httpx>=0.27,<1", "httpx>=0.28,<1"))
    elif change == "tools":
        target_file.write_text(target_file.read_text() + '\n[tool.example]\nlevel = "debug"\n')
    else:
        target_file.write_text(target_file.read_text() + "\n# change\n" if target_file.exists() else "// changed\n")
    _git(component_tree, "add", relative)
    _git(component_tree, "commit", "-q", "-m", "upgrade candidate")
    target = manifest_from_git(component_tree, "HEAD")

    assert decide(target, running, [], False).kind is expected


@pytest.mark.parametrize("relative, components", [
    ("looper/agents/proc_tree.py", {"keeper", "control_plane"}),
    ("looper/child_env.py", {"keeper", "control_plane"}),
    ("looper/agents/keeper/main.py", {"keeper", "control_plane"}),
    ("runners/example/index.ts", {"runners", "control_plane"}),
])
def test_keeper_and_runner_files_also_invalidate_control_plane(component_tree: Path, relative: str, components: set[str]):
    before = manifest_from_directory(component_tree)
    target = component_tree / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((target.read_text() if target.exists() else "") + "\n# changed component\n")
    _git(component_tree, "add", relative)
    after = manifest_from_directory(component_tree)
    changed = {name for name in before.components if before.components[name] != after.components[name]}
    assert changed == components


def test_all_tracked_files_are_classified():
    tracked = _git(ROOT, "ls-files", "-z").split("\0")
    check_coverage(path for path in tracked if path)


def test_unclassified_top_level_directory_fails_with_its_name():
    # A positive control proves that the test exercises the normal configuration.
    check_coverage(["docs/guide.md", "looper/agents/tiers/planner.py", "web/src/App.tsx"])
    with pytest.raises(ValueError, match="unclassified_component"):
        check_coverage(["unclassified_component/runtime.py"])


def test_changelog_fragment_directory_is_ignored_documentation_without_a_component():
    # Changelog fragments are release-note inputs like docs/: ignored for coverage,
    # so they belong to no test-shard component and never trip the tracked-file check.
    import tomllib

    from looper.components import CONFIG, _matches

    config = tomllib.loads(CONFIG.read_text())
    fragment = "changes/changelog-fragments.md"
    assert _matches(fragment, config["ignore"]["paths"])
    assert not any(_matches(fragment, spec["include"])
                   and not _matches(fragment, spec.get("exclude", ()))
                   for spec in config["components"].values())
    check_coverage(["changes/README.md", fragment, "changes/none-readme-typo.md"])


def test_mobile_client_directory_is_ignored_without_triggering_host_restart():
    # Native mobile client sources under mobile/ are built out-of-band (Xcode/SwiftPM)
    # and must never trigger a host service restart or trip tracked-file coverage.
    import tomllib

    from looper.components import CONFIG, _matches

    config = tomllib.loads(CONFIG.read_text())
    sample = "mobile/ios/LooperApp/App/LooperApp.swift"
    assert _matches(sample, config["ignore"]["paths"])
    assert not any(_matches(sample, spec["include"])
                   and not _matches(sample, spec.get("exclude", ()))
                   for spec in config["components"].values())
    check_coverage(["mobile/ios/README.md", sample, "mobile/ios/LooperKit/Package.swift"])


def test_adoption_seat_fingerprints_match_the_runtime_tool_listings():
    import hashlib
    import json

    from looper.agents.ops.room import tools_for
    from looper.agents.ops.vault import TOOLS as vault_tools
    from looper.agents.room import MemberKind

    adoption = manifest_from_directory(ROOT).adoption
    for role, member in (("worker", MemberKind.WORK), ("reviewer", MemberKind.REVIEW)):
        listing = [tool.listing() for tool in (*tools_for(member), *vault_tools)]
        expected = hashlib.sha256(json.dumps(listing, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert adoption["seat_tools"][role] == expected


def test_previous_release_probe_reads_current_seat_tool_declarations():
    import json

    from looper.agents.ops.room import tools_for
    from looper.agents.ops.vault import TOOLS as vault_tools
    from looper.agents.room import MemberKind
    from looper.components import SEAT_SOURCES

    # Frozen from v2.14.69: updating the current probe must not mask an upgrade incompatibility.
    probe = ROOT / "tests/fixtures/component_probe_v2_14_69.py"
    result = subprocess.run(
        [sys.executable, "-I", str(probe)],
        input=json.dumps({path: (ROOT / path).read_text() for path in SEAT_SOURCES}),
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        role: [tool.listing() for tool in (*tools_for(member), *vault_tools)]
        for role, member in (("worker", MemberKind.WORK), ("reviewer", MemberKind.REVIEW))
    }


def test_packaged_runner_aliases_have_the_same_fingerprints(component_tree: Path, tmp_path: Path):
    runner = component_tree / "runners/pi/src/main.ts"
    runner.parent.mkdir(parents=True)
    runner.write_text("export const runner = 'pi';\n")
    _git(component_tree, "add", "runners/pi/src/main.ts")
    _git(component_tree, "commit", "-q", "-m", "runner component")
    wheel = tmp_path / "looper.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path in (component_tree / "looper").rglob("*.py"):
            archive.write(path, path.relative_to(component_tree).as_posix())
        archive.write(component_tree / "looper/components.toml", "looper/components.toml")
        archive.write(runner, "looper/agents/runtimes/runner/pi_runner/src/main.ts")
        archive.writestr("looper/.runtime-fingerprint", runtime_fingerprint(component_tree))
    assert manifest_from_git(component_tree, "HEAD").components == manifest_from_wheel(wheel).components


def test_broken_runner_alias_is_not_silently_ignored(component_tree: Path):
    alias = component_tree / "looper/agents/runtimes/runner/pi_runner"
    alias.symlink_to("../../../../runners/wrong")
    _git(component_tree, "add", "looper/agents/runtimes/runner/pi_runner")
    with pytest.raises(ValueError, match="invalid component alias target.*pi_runner"):
        manifest_from_directory(component_tree)
    _git(component_tree, "add", "looper/agents/runtimes/runner/pi_runner")
    _git(component_tree, "commit", "-q", "-m", "broken runner alias")
    with pytest.raises(ValueError, match="invalid component alias target.*pi_runner"):
        manifest_from_git(component_tree, "HEAD")


@pytest.mark.parametrize("relative", ["looper/cli.py", "looper/file_edit.py", "looper/__init__.py", "looper/skill/looper-skill/SKILL.md"])
def test_cli_and_version_only_changes_do_not_restart(component_tree: Path, relative: str):
    before = manifest_from_directory(component_tree)
    target = component_tree / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text((target.read_text() if target.exists() else "") + "\n# CLI or version metadata\n")
    after = manifest_from_directory(component_tree)
    assert decide(after, before, [], False).kind is UpgradeKind.NOOP


@pytest.mark.parametrize("with_git", [True, False], ids=["git-checkout", "unpacked-directory"])
def test_recorded_web_fingerprint_skips_web_source_reads_and_matches_full_manifest(
    component_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_git: bool,
):
    from looper import components as components_mod

    source = component_tree / "web/src/App.tsx"
    source.parent.mkdir(parents=True)
    source.write_text("export default 'dashboard';\n")
    index = component_tree / "web/index.html"
    index.write_text("<html><body>src</body></html>\n")
    dist = component_tree / "web/dist"
    dist.mkdir()
    built = dist / "index.html"
    built.write_text("<html>dashboard</html>\n")
    _git(component_tree, "add", "web/src/App.tsx", "web/index.html")
    _git(component_tree, "commit", "-q", "-m", "web sources")

    root = component_tree
    if not with_git:
        root = tmp_path / "unpacked"
        shutil.copytree(component_tree, root, ignore=shutil.ignore_patterns(".git"))
        dist = root / "web/dist"
        built = dist / "index.html"

    # Compute the full manifest before recording web/dist/.source-fingerprint.
    full = manifest_from_directory(root)
    recorded = record_web_source(root, dist)
    assert recorded == full.components["web"]

    reads: list[Path] = []
    real_read_bytes = Path.read_bytes

    def tracking_read_bytes(self: Path) -> bytes:
        reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", tracking_read_bytes)
    fast = manifest_from_directory(root)
    monkeypatch.undo()

    # Exact field-for-field match with the full source scan (excluding timestamp).
    assert fast.version == full.version
    assert fast.components == full.components
    assert fast.adoption == full.adoption
    assert fast.verification == full.verification

    # No web source files were read, while built assets under web/dist were still verified.
    rel_reads = {p.relative_to(root).as_posix() for p in reads if p.is_relative_to(root)}
    assert not any(p.startswith("web/") and not p.startswith("web/dist/") for p in rel_reads)
    assert "web/dist/index.html" in rel_reads

    # Modifying a built asset still changes verification["web"] without changing components["web"].
    built.write_text("<html>rebuilt</html>\n")
    rebuilt = manifest_from_directory(root)
    assert rebuilt.components["web"] == recorded
    assert rebuilt.verification["web"] != fast.verification["web"]

    # An invalid recorded source fingerprint still fails with ValueError.
    (dist / components_mod.WEB_SOURCE_RECORD).write_text("not-a-valid-sha256\n")
    with pytest.raises(ValueError, match="invalid recorded component source fingerprint"):
        manifest_from_directory(root)


def test_manifest_hashes_overlapping_keeper_and_runner_files_once(
    component_tree: Path, monkeypatch: pytest.MonkeyPatch,
):
    from looper import components as components_mod

    runner = component_tree / "runners/example/index.ts"
    runner.parent.mkdir(parents=True)
    runner_bytes = b"export const uniqueRunnerPayload = 'dedup-check-runner';\n"
    runner.write_bytes(runner_bytes)
    keeper_file = component_tree / "looper/agents/keeper/dedup_check.py"
    keeper_file.parent.mkdir(parents=True, exist_ok=True)
    keeper_bytes = b"UNIQUE_KEEPER_PAYLOAD = 'dedup-check-keeper'\n"
    keeper_file.write_bytes(keeper_bytes)
    _git(component_tree, "add", "runners/example/index.ts", "looper/agents/keeper/dedup_check.py")

    hashed_payloads: list[bytes] = []
    real_sha = components_mod._sha

    def counting_sha(data: bytes) -> str:
        hashed_payloads.append(data)
        return real_sha(data)

    monkeypatch.setattr(components_mod, "_sha", counting_sha)
    manifest_from_directory(component_tree)

    assert hashed_payloads.count(runner_bytes) == 1
    assert hashed_payloads.count(keeper_bytes) == 1


@pytest.mark.parametrize("with_git", [True, False], ids=["git-checkout", "unpacked-directory"])
def test_recorded_web_fingerprint_preserves_cross_component_files_under_web(
    component_tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_git: bool,
):
    # Extend control_plane to include a shared file under web/ and an overlapping file under web/src/
    # so we verify that web/dist/.source-fingerprint skips ONLY web-only sources and never drops
    # cross-component inputs.
    config_file = component_tree / "looper/components.toml"
    config_text = config_file.read_text()
    old_line = 'include = ["looper/**", "runners/**", "pyproject.toml", "uv.lock"]'
    new_line = 'include = ["looper/**", "runners/**", "pyproject.toml", "uv.lock", "web/shared/**", "web/src/shared.ts"]'
    assert old_line in config_text
    config_file.write_text(config_text.replace(old_line, new_line, 1))

    web_only = component_tree / "web/src/App.tsx"
    web_only.parent.mkdir(parents=True, exist_ok=True)
    web_only.write_text("export default 'web-only';\n")
    shared_in_src = component_tree / "web/src/shared.ts"
    shared_in_src.write_text("export const PROTO = 1;\n")
    shared_outside_src = component_tree / "web/shared/schema.json"
    shared_outside_src.parent.mkdir(parents=True, exist_ok=True)
    shared_outside_src.write_text('{"v": 1}\n')
    dist = component_tree / "web/dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<html>dashboard</html>\n")
    _git(component_tree, "add", "looper/components.toml", "web/src/App.tsx",
         "web/src/shared.ts", "web/shared/schema.json")
    _git(component_tree, "commit", "-q", "-m", "cross-component web files")

    root = component_tree
    if not with_git:
        root = tmp_path / "unpacked"
        shutil.copytree(component_tree, root, ignore=shutil.ignore_patterns(".git"))
        dist = root / "web/dist"
        shared_outside_src = root / "web/shared/schema.json"
        shared_in_src = root / "web/src/shared.ts"

    full = manifest_from_directory(root)
    recorded = record_web_source(root, dist)
    assert recorded == full.components["web"]

    reads: list[Path] = []
    real_read_bytes = Path.read_bytes

    def tracking_read_bytes(self: Path) -> bytes:
        reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", tracking_read_bytes)
    fast = manifest_from_directory(root)
    monkeypatch.undo()

    # Identical to full directory scan and git tree manifest.
    assert fast.components == full.components
    assert fast.adoption == full.adoption
    assert fast.verification == full.verification
    if with_git:
        assert fast.components == manifest_from_git(component_tree, "HEAD").components

    rel_reads = {p.relative_to(root).as_posix() for p in reads if p.is_relative_to(root)}
    # Web-only source file is still skipped, while cross-component files under web/ ARE read.
    assert "web/src/App.tsx" not in rel_reads
    assert "web/shared/schema.json" in rel_reads
    assert "web/src/shared.ts" in rel_reads
    assert "looper/components.toml" in rel_reads

    # Changing a cross-component file under web/ changes control_plane without changing web.
    shared_outside_src.write_text('{"v": 2}\n')
    after_shared = manifest_from_directory(root)
    assert after_shared.components["control_plane"] != fast.components["control_plane"]
    assert after_shared.components["web"] == recorded

    shared_in_src.write_text("export const PROTO = 2;\n")
    after_overlap = manifest_from_directory(root)
    assert after_overlap.components["control_plane"] != after_shared.components["control_plane"]
    assert after_overlap.components["web"] == recorded
