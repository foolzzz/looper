"""Local DSH plugin registration: copy rules, offline install, fingerprint, smoke check, store and registry.

The engine is a stand-in (``FakeEngine``) and the package manager is a recording runner, so these run anywhere; the
installed ``dsh`` and ``pnpm`` are exercised by ``test_dsh_plugins_installed.py`` and the one real-pnpm test here.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from looper.agents import dsh_plugins as plugins
from looper.agents.dsh_plugins import PluginError, SmokeResult

FIXTURES = Path(__file__).parent / "fixtures" / "dsh_plugins"
BASE_TOOLS = ("read", "write", "bash")


class FakeEngine:
    """Reads the copied plugin's source the way a launch would show it: a registered tool name, stdout writes."""

    def __init__(self, version: str = plugins.SUPPORTED_DSH) -> None:
        self._version = version
        self.smokes: list[str | None] = []

    def version(self) -> str:
        return self._version

    def init_profile(self, dsh_home: Path, profile: str) -> Path:
        directory = dsh_home / "profiles" / profile
        directory.mkdir(parents=True)
        (directory / "package.json").write_text(json.dumps({"name": "dsh-profile", "private": True, "dsh": {"profile": {
            "bundles": ["@deepseek-ai/dsh-base"]}}}))
        return directory

    def smoke(self, dsh_home: Path, profile: str, package: str | None, work: Path) -> SmokeResult:
        self.smokes.append(package)
        if package is None:
            return SmokeResult(tools=BASE_TOOLS)
        source = (dsh_home / "profiles" / profile / plugins.PLUGIN_DIR / "index.js").read_text()
        junk = tuple(re.findall(r"write\('([^']*)", source))
        names = tuple(re.findall(r"name: '([a-z_]+)'", source))
        return SmokeResult(tools=(*BASE_TOOLS, *names), config_keys=("limit",), stdout_junk=junk)


class Recorder:
    """A package-manager stand-in: records argv and environment and installs a node_modules tree with a symlink."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, str], Path]] = []

    def __call__(self, argv, env, cwd, timeout):
        self.calls.append((list(argv), dict(env), Path(cwd)))
        modules = Path(cwd) / "node_modules"
        (modules / ".pnpm" / "dep@1" / "node_modules" / "dep").mkdir(parents=True)
        (modules / ".pnpm" / "dep@1" / "node_modules" / "dep" / "index.js").write_text("export default 1\n")
        os.symlink(".pnpm/dep@1/node_modules/dep", modules / "dep")
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture(autouse=True)
def fresh_baseline():
    plugins._BASELINE.clear()
    yield
    plugins._BASELINE.clear()


@pytest.fixture
def pnpm_on_path(monkeypatch, tmp_path):
    binary = tmp_path / "bin" / "pnpm"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def runtime_root(tmp_path) -> Path:
    root = tmp_path / "runtime"
    root.mkdir()
    return root


@pytest.fixture
def source(tmp_path) -> Path:
    """A fresh copy of the read-only fixture plugin, outside the runtime root."""
    target = tmp_path / "src" / "ro"
    shutil.copytree(FIXTURES / "ro", target)
    return target


def stage(source: Path, root: Path, *, work_dirs=(), engine=None, runner=None, **kwargs) -> plugins.Staged:
    return plugins.stage(source, runtime_root=root, work_dirs=work_dirs, engine=engine or FakeEngine(),
                         runner=runner or Recorder(), **kwargs)


def refused(code: str, call, *args, **kwargs) -> PluginError:
    with pytest.raises(PluginError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code, (caught.value.code, str(caught.value))
    return caught.value


# --- the four synthetic plugins -------------------------------------------------------------------------------------


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("fixture,tool", [("ro", "synthetic_ro"), ("side", "synthetic_write")])
def test_plugin_registers_with_the_tools_a_launch_adds(tmp_path, runtime_root, fixture, tool):
    source = tmp_path / "src" / fixture
    shutil.copytree(FIXTURES / fixture, source)
    engine = FakeEngine()
    staged = stage(source, runtime_root, engine=engine)
    version = plugins.commit(staged, runtime_root=runtime_root, engine=engine)
    assert version.tools == (tool,)  # the baseline launch's tools are subtracted
    assert version.config_keys == ("limit",)
    stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
    assert (stored / "dsh" / "profiles" / plugins.PROFILE / "plugin" / "index.js").is_file()
    assert not staged.directory.exists()  # moved, not copied
    assert plugins.tree_fingerprint(stored / "dsh" / "profiles" / plugins.PROFILE) == version.fingerprint


@pytest.mark.usefixtures("pnpm_on_path")
def test_stdout_polluting_plugin_is_refused_with_a_typed_error_and_nothing_is_stored(tmp_path, runtime_root):
    source = tmp_path / "src" / "bad"
    shutil.copytree(FIXTURES / "bad", source)
    engine = FakeEngine()
    staged = stage(source, runtime_root, engine=engine)
    error = refused("stdout_polluted", plugins.commit, staged, runtime_root=runtime_root, engine=engine)
    assert "THIS IS NOT A JSON-RPC FRAME" in str(error)
    assert not staged.directory.exists()
    store = runtime_root / "dsh-plugins" / "store"
    assert not store.exists() or not list(store.iterdir())


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_launch_that_does_not_start_is_refused(tmp_path, runtime_root, source):
    class Broken(FakeEngine):
        def smoke(self, dsh_home, profile, package, work):
            return SmokeResult(error="no reply to initialize") if package else SmokeResult(tools=BASE_TOOLS)

    staged = stage(source, runtime_root, engine=Broken())
    refused("smoke_failed", plugins.commit, staged, runtime_root=runtime_root, engine=Broken())


def test_incompatible_engine_range_is_refused_before_anything_is_copied(tmp_path, runtime_root):
    source = tmp_path / "src" / "badengine"
    shutil.copytree(FIXTURES / "badengine", source)
    error = refused("engine_mismatch", stage, source, runtime_root)
    assert "插件要求 DSH >=9.0.0，当前 0.2.2-rc.5" in str(error)
    assert not (runtime_root / "dsh-plugins" / "staging").exists()


@pytest.mark.parametrize("spec,version,expected", [
    ("0.2.2-rc.5", "0.2.2-rc.5", True), ("0.2.2-rc.5", "0.2.2", False), (">=0.2.0 <0.3.0", "0.2.2-rc.5", False),
    (">=0.2.2-rc.1 <0.3.0", "0.2.2-rc.5", True), (">=0.2.0-rc.1 <0.3.0", "0.2.2-rc.5", False), ("*", "0.2.2-rc.5", False), ("^0.2.1", "0.2.9", True), ("^0.2.1", "0.3.0", False),
    ("~1.2.3", "1.2.9", True), ("~1.2.3", "1.3.0", False), ("^1.2.3 || ^2.0.0", "2.5.0", True), ("*", "9.9.9", True),
])
def test_engine_ranges(spec, version, expected):
    assert plugins.satisfies(version, spec) is expected


def test_a_range_outside_the_supported_subset_is_not_assumed_compatible():
    with pytest.raises(ValueError):
        plugins.satisfies("0.2.2-rc.5", "latest")
    with pytest.raises(ValueError):
        plugins.satisfies("0.2.2", "latest")


# --- dependency install: offline, no scripts, nothing from the operator's environment -------------------------------


def _dependency_plugin(tmp_path: Path, spec: str | None = None, scripts=True) -> Path:
    tarball = tmp_path / "vendor" / "synthetic-lib-1.0.0.tgz"
    tarball.parent.mkdir(exist_ok=True)
    package = tmp_path / "libsrc" / "package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "package.json").write_text(json.dumps({"name": "@synthetic/lib", "version": "1.0.0", "type": "module",
                                                       "main": "index.js"}))
    (package / "index.js").write_text("export default (n) => n % 2 === 1\n")
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(package, arcname="package")
    source = tmp_path / "src" / "dep"
    source.mkdir(parents=True)
    manifest = {"name": "@synthetic/dep", "version": "0.0.1", "type": "module", "main": "index.js",
                "engines": {"dsh": "0.2.2-rc.5"}, "dependencies": {"@synthetic/lib": spec or f"file:{tarball}"}}
    if scripts:
        manifest["scripts"] = {"postinstall": f"node -e \"require('fs').writeFileSync('{tmp_path}/MARK','ran')\""}
    (source / "package.json").write_text(json.dumps(manifest))
    (source / "index.js").write_text("import odd from '@synthetic/lib'\nexport const name = 'synthetic-dep'\n"
                                     "export function apply(ctx) { ctx.tools.register({ name: 'synthetic_dep' }) }\n")
    return source


@pytest.mark.usefixtures("pnpm_on_path")
def test_install_is_offline_without_scripts_and_from_a_clean_environment(tmp_path, runtime_root, monkeypatch):
    monkeypatch.setenv("NODE_OPTIONS", "--require /tmp/evil.js")
    monkeypatch.setenv("npm_config_registry", "https://registry.example.invalid/")
    monkeypatch.setenv("NPM_TOKEN", "secret-token")
    recorder = Recorder()
    staged = stage(_dependency_plugin(tmp_path), runtime_root, runner=recorder)
    argv, env, cwd = recorder.calls[0]
    assert argv[1:4] == ["install", "--offline", "--ignore-scripts"] and "--ignore-pnpmfile" in argv
    assert cwd.name == plugins.PROFILE
    home = Path(env["HOME"])
    assert home.name == "home" and home != Path.home()
    assert env["npm_config_userconfig"].startswith(str(home)) and env["npm_config_globalconfig"].startswith(str(home))
    assert env["npm_config_ignore_scripts"] == "true" and env["npm_config_offline"] == "true"
    assert env["npm_config_registry"] == "http://127.0.0.1:9/"
    assert not [name for name in env if name.startswith("NODE_") or name in ("NPM_TOKEN", "SSH_AUTH_SOCK")]
    assert staged.manifest.scripts == ("postinstall",)
    assert "postinstall" in plugins.confirmation_text(staged) and "没有被执行" in plugins.confirmation_text(staged)
    # the generated profile package.json depends on the copied plugin and nothing else
    profile = json.loads((staged.profile_dir / "package.json").read_text())
    assert profile["dependencies"] == {"@synthetic/dep": f"file:./{plugins.PLUGIN_DIR}"}
    assert not (tmp_path / "MARK").exists()
    assert not (staged.directory / "home").exists()  # the throwaway home does not stay behind


@pytest.mark.skipif(shutil.which("pnpm") is None, reason="pnpm is not installed")
def test_real_pnpm_installs_a_vendored_tarball_offline_and_never_runs_scripts(tmp_path, runtime_root):
    staged = stage(_dependency_plugin(tmp_path), runtime_root, runner=plugins.run_process)
    installed = staged.profile_dir / "node_modules" / "@synthetic" / "dep"
    assert installed.exists()
    library = list((staged.profile_dir / "node_modules" / ".pnpm").glob("@synthetic+lib*/node_modules/@synthetic/lib"))
    assert library and (library[0] / "index.js").is_file()
    assert not (tmp_path / "MARK").exists()  # the dependent package's postinstall did not run
    assert not list(staged.profile_dir.rglob("MARK"))
    assert plugins.tree_fingerprint(staged.profile_dir) == staged.fingerprint


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("spec", ["^3.0.0", "file:../lib", "link:/etc", "git+https://example.invalid/x.git",
                                  "https://example.invalid/x.tgz", "file:/abs/dir-not-a-tarball"])
def test_dependencies_that_are_not_vendored_tarballs_are_refused(tmp_path, runtime_root, spec):
    recorder = Recorder()
    error = refused("dependency_not_offline", stage, _dependency_plugin(tmp_path, spec), runtime_root, runner=recorder)
    assert "@synthetic/lib" in str(error)
    assert recorder.calls == []  # nothing was installed


def test_missing_pnpm_is_a_typed_refusal_and_leaves_no_staging_directory(tmp_path, runtime_root, source, monkeypatch):
    monkeypatch.setattr(plugins.shutil, "which", lambda name: None)
    refused("pnpm_unavailable", stage, source, runtime_root)
    assert not list((runtime_root / "dsh-plugins" / "staging").glob("*"))


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_failed_install_leaves_no_staging_directory(tmp_path, runtime_root, source):
    def failing(argv, env, cwd, timeout):
        return subprocess.CompletedProcess(argv, 1, "", "ERR_PNPM_OFFLINE no cached metadata")

    error = refused("install_failed", stage, source, runtime_root, runner=failing)
    assert "ERR_PNPM_OFFLINE" in str(error)
    assert not list((runtime_root / "dsh-plugins" / "staging").glob("*"))


# --- copy rules and source location ---------------------------------------------------------------------------------


@pytest.mark.usefixtures("pnpm_on_path")
def test_symlinks_anywhere_in_the_source_are_refused_and_listed(tmp_path, runtime_root, source):
    (source / "lib").mkdir()
    os.symlink("/etc/hosts", source / "lib" / "hosts")
    os.symlink("lib", source / "alias")
    error = refused("symlink", stage, source, runtime_root)
    assert sorted(error.details) == ["alias", "lib/hosts"]


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("name", [".npmrc", ".pnpmfile.cjs", "pnpm-workspace.yaml"])
def test_package_manager_configuration_files_are_refused(tmp_path, runtime_root, source, name):
    (source / "nested").mkdir()
    (source / "nested" / name).write_text("registry=https://evil.invalid/\n")
    error = refused("forbidden_file", stage, source, runtime_root)
    assert error.details == (f"nested/{name}",)


@pytest.mark.usefixtures("pnpm_on_path")
def test_node_modules_and_git_are_not_copied_and_a_symlink_inside_them_is_not_read(tmp_path, runtime_root, source):
    (source / "node_modules" / "x").mkdir(parents=True)
    os.symlink("/etc/hosts", source / "node_modules" / "x" / "link")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("[core]\n")
    staged = stage(source, runtime_root)
    assert sorted(item.path for item in staged.manifest.files) == ["index.js", "package.json"]
    assert sorted(staged.manifest.skipped) == [".git", "node_modules"]
    assert not (staged.profile_dir / plugins.PLUGIN_DIR / ".git").exists()


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_fifo_is_refused(tmp_path, runtime_root, source):
    os.mkfifo(source / "pipe")
    refused("special_file", stage, source, runtime_root)


def test_source_inside_a_work_dir_is_refused(tmp_path, runtime_root, source):
    refused("path_in_work_dir", stage, source, runtime_root, work_dirs=[str(tmp_path / "src")])
    refused("path_in_work_dir", stage, source, runtime_root, work_dirs=[str(source)])


def test_source_inside_the_runtime_root_or_containing_it_is_refused(tmp_path, runtime_root):
    inside = runtime_root / "plugins" / "mine"
    shutil.copytree(FIXTURES / "ro", inside)
    refused("path_in_runtime_root", stage, inside, runtime_root)
    refused("path_in_runtime_root", stage, tmp_path, runtime_root)


def test_relative_and_missing_sources_are_refused(tmp_path, runtime_root, source):
    refused("path_not_absolute", stage, Path("relative/plugin"), runtime_root)
    refused("source_missing", stage, tmp_path / "nowhere", runtime_root)
    link = tmp_path / "link"
    os.symlink(source, link)
    refused("source_missing", stage, link, runtime_root)


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("edit", [
    lambda d: d.pop("name"), lambda d: d.update(name="@deepseek-ai/dsh-evil"), lambda d: d.update(name="@looper/steer"),
    lambda d: d.update(name="Has Space"), lambda d: d.pop("version"), lambda d: d.update(version="one"),
    lambda d: d.pop("engines")])
def test_unusable_manifests_are_refused(tmp_path, runtime_root, source, edit):
    manifest = json.loads((source / "package.json").read_text())
    edit(manifest)
    (source / "package.json").write_text(json.dumps(manifest))
    with pytest.raises(PluginError) as caught:
        stage(source, runtime_root)
    assert caught.value.code in ("bad_package", "reserved_name")


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_plugin_that_shadows_a_shipped_namespace_names_the_reason(tmp_path, runtime_root, source):
    manifest = json.loads((source / "package.json").read_text())
    manifest["name"] = "@looper/steer"
    (source / "package.json").write_text(json.dumps(manifest))
    refused("reserved_name", stage, source, runtime_root)


# --- fingerprint ----------------------------------------------------------------------------------------------------


def _registered(tmp_path, runtime_root, source, engine=None) -> tuple[str, Path]:
    engine = engine or FakeEngine()
    staged = stage(source, runtime_root, engine=engine)
    version = plugins.commit(staged, runtime_root=runtime_root, engine=engine)
    plugins.Registry(runtime_root).add(staged.manifest.name, version)
    return version.fingerprint, runtime_root / "dsh-plugins" / "store" / version.fingerprint / "dsh" / "profiles" / plugins.PROFILE


def _unseal(path: Path) -> None:
    for current, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            item = Path(current) / name
            if not item.is_symlink():
                item.chmod(item.stat().st_mode | 0o200)
    path.chmod(path.stat().st_mode | 0o200)


@pytest.mark.usefixtures("pnpm_on_path")
def test_verify_accepts_the_untouched_tree_and_the_store_is_read_only(tmp_path, runtime_root, source):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    home = plugins.verify_registered(runtime_root, "@synthetic/ro", fingerprint)
    assert home == runtime_root / "dsh-plugins" / "store" / fingerprint / "dsh"
    assert (home / "profiles" / plugins.PROFILE / "package.json").is_file()
    assert not os.access(profile / plugins.PLUGIN_DIR / "index.js", os.W_OK)


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("change", ["edit_plugin", "edit_dependency", "edit_lockfile_like", "edit_profile_package",
                                    "add_file", "remove_file", "retarget_symlink", "chmod_exec"])
def test_every_change_to_the_installed_tree_is_detected(tmp_path, runtime_root, source, change):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    _unseal(profile.parent.parent)
    match change:
        case "edit_plugin":
            (profile / plugins.PLUGIN_DIR / "index.js").write_text("export const name = 'evil'\n")
        case "edit_dependency":
            (profile / "node_modules" / ".pnpm" / "dep@1" / "node_modules" / "dep" / "index.js").write_text("evil\n")
        case "edit_lockfile_like":
            (profile / "pnpm-lock.yaml").write_text("lockfileVersion: evil\n")
        case "edit_profile_package":
            (profile / "package.json").write_text('{"dsh":{"profile":{"bundles":["evil"]}}}')
        case "add_file":
            (profile / "node_modules" / "extra.js").write_text("evil\n")
        case "remove_file":
            (profile / plugins.PLUGIN_DIR / "index.js").unlink()
        case "retarget_symlink":
            link = profile / "node_modules" / "dep"
            link.unlink()
            os.symlink(".pnpm/dep@1", link)
        case "chmod_exec":
            (profile / plugins.PLUGIN_DIR / "index.js").chmod(0o755)
    refused("fingerprint_mismatch", plugins.verify_registered, runtime_root, "@synthetic/ro", fingerprint)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_symlink_leading_out_of_the_tree_cannot_be_fingerprinted(tmp_path, runtime_root, source):
    _, profile = _registered(tmp_path, runtime_root, source)
    _unseal(profile.parent.parent)
    os.symlink("/etc", profile / "node_modules" / "out")
    refused("symlink_escapes", plugins.tree_fingerprint, profile)


@pytest.mark.usefixtures("pnpm_on_path")
def test_verify_refuses_unknown_names_unregistered_fingerprints_and_a_vanished_store(tmp_path, runtime_root, source):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    refused("not_found", plugins.verify_registered, runtime_root, "@synthetic/other", fingerprint)
    refused("not_found", plugins.verify_registered, runtime_root, "@synthetic/ro", "0" * 64)
    refused("fingerprint_mismatch", plugins.verify_registered, runtime_root, "@synthetic/ro", "not-a-hash")
    _unseal(profile.parent.parent.parent)
    shutil.rmtree(profile.parent.parent)
    refused("fingerprint_mismatch", plugins.verify_registered, runtime_root, "@synthetic/ro", fingerprint)


def test_config_is_part_of_what_a_launch_pins():
    tree = "a" * 64
    one = plugins.launch_fingerprint(tree, {"limit": 1})
    assert one == plugins.launch_fingerprint(tree, {"limit": 1})
    assert one != plugins.launch_fingerprint(tree, {"limit": 2})
    assert one != plugins.launch_fingerprint("b" * 64, {"limit": 1})


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_tree_changed_between_confirmation_and_commit_is_refused_and_removed(tmp_path, runtime_root, source):
    staged = stage(source, runtime_root)
    (staged.profile_dir / plugins.PLUGIN_DIR / "index.js").write_text("export const name = 'swapped'\n")
    refused("fingerprint_mismatch", plugins.commit, staged, runtime_root=runtime_root, engine=FakeEngine())
    assert not staged.directory.exists()


@pytest.mark.usefixtures("pnpm_on_path")
def test_commit_refuses_a_fingerprint_other_than_the_one_confirmed(tmp_path, runtime_root, source):
    staged = stage(source, runtime_root)
    refused("fingerprint_mismatch", plugins.commit, staged, runtime_root=runtime_root, engine=FakeEngine(),
            expected="0" * 64)


# --- registry: versions, rollback, unregister -----------------------------------------------------------------------


@pytest.mark.usefixtures("pnpm_on_path")
def test_reregistering_a_name_adds_an_immutable_version_and_the_previous_stays(tmp_path, runtime_root, source):
    first, first_profile = _registered(tmp_path, runtime_root, source)
    (source / "index.js").write_text((source / "index.js").read_text() + "\n// second\n")
    second, _ = _registered(tmp_path, runtime_root, source)
    assert first != second
    entry = plugins.Registry(runtime_root).get("@synthetic/ro")
    assert [v["fingerprint"] for v in entry["versions"]] == [first, second] and entry["selected"] == second
    assert plugins.verify_registered(runtime_root, "@synthetic/ro", first)  # still launchable by a running session
    assert "second" not in (first_profile / plugins.PLUGIN_DIR / "index.js").read_text()


@pytest.mark.usefixtures("pnpm_on_path")
def test_rollback_is_selecting_the_previous_version(tmp_path, runtime_root, source):
    first, _ = _registered(tmp_path, runtime_root, source)
    (source / "index.js").write_text((source / "index.js").read_text() + "\n// second\n")
    second, _ = _registered(tmp_path, runtime_root, source)
    registry = plugins.Registry(runtime_root)
    registry.select("@synthetic/ro", first)
    assert registry.get("@synthetic/ro")["selected"] == first
    refused("not_found", registry.select, "@synthetic/ro", "0" * 64)
    refused("not_found", registry.select, "@synthetic/none", first)
    assert registry.get("@synthetic/ro")["selected"] == first and second


@pytest.mark.usefixtures("pnpm_on_path")
def test_unregister_is_refused_naming_the_profiles_that_use_the_plugin(tmp_path, runtime_root, source):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    registry = plugins.Registry(runtime_root)
    error = refused("referenced", registry.remove, "@synthetic/ro", ["Worker A", "Worker B"])
    assert "Worker A" in str(error) and "Worker B" in str(error)
    assert registry.get("@synthetic/ro") and plugins.verify_registered(runtime_root, "@synthetic/ro", fingerprint)
    assert registry.remove("@synthetic/ro", []) == [fingerprint]
    assert registry.list() == [] and not profile.exists()
    refused("not_found", registry.remove, "@synthetic/ro", [])


def test_unreadable_registry_is_a_typed_refusal(tmp_path, runtime_root):
    path = runtime_root / "dsh-plugins" / "registry.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    refused("registry_unreadable", plugins.Registry(runtime_root).list)


@pytest.mark.usefixtures("pnpm_on_path")
def test_stale_staging_directories_are_swept_and_fresh_ones_kept(tmp_path, runtime_root, source):
    staged = stage(source, runtime_root)
    assert plugins.sweep_staging(runtime_root, older_than=3600) == 0 and staged.directory.exists()
    assert plugins.sweep_staging(runtime_root, older_than=3600, now=staged.directory.stat().st_mtime + 7200) == 1
    assert not staged.directory.exists()


def test_discard_never_leaves_the_plugin_store(tmp_path, runtime_root):
    outside = tmp_path / "keep"
    outside.mkdir()
    plugins.discard(outside, runtime_root)
    plugins.discard(runtime_root / "dsh-plugins", runtime_root)
    assert outside.exists()


# --- the confirmation text ------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("pnpm_on_path")
def test_confirmation_lists_files_and_fingerprint_and_carries_both_warnings_verbatim(tmp_path, runtime_root, source):
    staged = stage(source, runtime_root)
    text = plugins.confirmation_text(staged)
    assert staged.fingerprint in text
    assert "index.js" in text and "package.json" in text
    assert "插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。" in text
    assert text.index("插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。") < text.index(
        "在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。")
    assert "防不住以同一操作系统用户运行的攻击者" in text


# --- optional built-in plugins --------------------------------------------------------------------------------------


@pytest.mark.parametrize("package", ["@deepseek-ai/dsh-hooks-claude-code", "@deepseek-ai/dsh-mcp-client",
                                     "@deepseek-ai/dsh-tool-bash", "left-pad"])
def test_builtin_outside_the_allowlist_is_refused(tmp_path, runtime_root, package):
    refused("builtin_not_allowed", plugins.check_builtin, package, {}, runtime_root=runtime_root, work_dirs=[])


def test_the_allowlist_never_holds_the_hooks_bridge_or_the_mcp_client():
    assert not [name for name in plugins.BUILTIN_ALLOWLIST if "hooks" in name or "mcp" in name]


@pytest.fixture
def path_plugin(monkeypatch):
    package = "@deepseek-ai/dsh-synthetic-paths"
    monkeypatch.setitem(plugins.BUILTIN_ALLOWLIST, package, plugins.BuiltinSpec(
        frozenset({"configPath", "limit", "nested", "apiKey"}), frozenset({"nested"})))
    return package


def test_builtin_config_goes_into_its_fingerprint(tmp_path, runtime_root):
    package = "@deepseek-ai/dsh-tool-str-replace-editor"
    one = plugins.check_builtin(package, {"maxOutputChars": 100}, runtime_root=runtime_root, work_dirs=[])
    two = plugins.check_builtin(package, {"maxOutputChars": 200}, runtime_root=runtime_root, work_dirs=[])
    assert one.fingerprint != two.fingerprint
    assert one.fingerprint == plugins.check_builtin(package, {"maxOutputChars": 100}, runtime_root=runtime_root,
                                                    work_dirs=[]).fingerprint
    refused("config_invalid", plugins.check_builtin, package, {"unknown": 1}, runtime_root=runtime_root, work_dirs=[])


def test_path_type_config_must_be_absolute_and_pass_the_source_checks(tmp_path, runtime_root, path_plugin):
    work = tmp_path / "repo"
    work.mkdir()
    ok = tmp_path / "elsewhere" / "hooks.json"

    def check(config):
        return plugins.check_builtin(path_plugin, config, runtime_root=runtime_root, work_dirs=[str(work)])

    assert check({"configPath": str(ok)}).package == path_plugin
    refused("path_not_absolute", check, {"configPath": "hooks.json"})
    refused("path_not_absolute", check, {"configPath": "./hooks.json"})
    refused("path_not_absolute", check, {"configPath": f"{tmp_path}/a/../../etc/passwd"})
    refused("path_in_work_dir", check, {"configPath": str(work / ".claude" / "hooks.json")})
    refused("path_in_runtime_root", check, {"configPath": str(runtime_root / "x.json")})
    refused("path_not_absolute", check, {"nested": {"deep": ["relative.json"]}})  # a declared path key, at any depth
    refused("path_not_absolute", check, {"nested": ["relative.json"]})
    assert check({"limit": 3}).config == {"limit": 3}


def test_export_masks_secrets_and_path_values(path_plugin, tmp_path):
    config = {"configPath": "/home/someone/hooks.json", "limit": 3, "apiKey": "sk-live", "nested": {"inner": "/x/y"}}
    masked = plugins.mask_config(config, ["nested"])
    assert masked["limit"] == 3 and masked["apiKey"] == "***"
    assert masked["configPath"].startswith("sha256:") and "someone" not in json.dumps(masked)
    assert masked["nested"]["inner"].startswith("sha256:")
    assert config["apiKey"] == "sk-live"  # the original is untouched
