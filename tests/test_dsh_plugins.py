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
    assert (stored / "plugin" / "index.js").is_file()
    assert not staged.directory.exists()  # moved, not copied; the scratch copy of the smoke launch is gone too
    assert plugins.tree_fingerprint(stored) == version.fingerprint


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
    tarball = tmp_path / "src" / "dep" / "vendor" / "synthetic-lib-1.0.0.tgz"
    tarball.parent.mkdir(parents=True, exist_ok=True)
    package = tmp_path / "libsrc" / "package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "package.json").write_text(json.dumps({"name": "@synthetic/lib", "version": "1.0.0", "type": "module",
                                                       "main": "index.js"}))
    (package / "index.js").write_text("export default (n) => n % 2 === 1\n")
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(package, arcname="package")
    source = tmp_path / "src" / "dep"
    source.mkdir(parents=True, exist_ok=True)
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
    assert cwd.name == plugins.TREE_DIR
    home = Path(env["HOME"])
    assert home.name == "home" and home != Path.home()
    assert env["npm_config_userconfig"].startswith(str(home)) and env["npm_config_globalconfig"].startswith(str(home))
    assert env["npm_config_ignore_scripts"] == "true" and env["npm_config_offline"] == "true"
    assert env["npm_config_registry"] == "http://127.0.0.1:9/"
    assert not [name for name in env if name.startswith("NODE_") or name in ("NPM_TOKEN", "SSH_AUTH_SOCK")]
    assert staged.manifest.scripts == ("postinstall",)
    assert "postinstall" in plugins.confirmation_text(staged) and "没有被执行" in plugins.confirmation_text(staged)
    # the generated install manifest depends on the copied plugin; the vendored tarball is read from the copy
    manifest = json.loads((staged.tree / "package.json").read_text())
    assert manifest["dependencies"] == {"@synthetic/dep": f"file:./{plugins.PLUGIN_DIR}"}
    assert manifest["pnpm"]["overrides"] == {"@synthetic/lib": f"file:./{plugins.PLUGIN_DIR}/vendor/synthetic-lib-1.0.0.tgz"}
    assert "vendor/synthetic-lib-1.0.0.tgz" in [item.path for item in staged.manifest.files]  # listed with its hash
    assert not (tmp_path / "MARK").exists()
    assert not (staged.directory / "home").exists()  # the throwaway home does not stay behind


@pytest.mark.skipif(shutil.which("pnpm") is None, reason="pnpm is not installed")
def test_real_pnpm_installs_a_vendored_tarball_offline_and_never_runs_scripts(tmp_path, runtime_root):
    staged = stage(_dependency_plugin(tmp_path), runtime_root, runner=plugins.run_process)
    installed = staged.tree / "node_modules" / "@synthetic" / "dep"
    assert installed.exists()
    assert (staged.tree / "node_modules" / "@synthetic" / "lib" / "index.js").is_file()
    assert not (tmp_path / "MARK").exists()  # the dependent package's postinstall did not run
    assert not list(staged.tree.rglob("MARK"))
    assert plugins.tree_fingerprint(staged.tree) == staged.fingerprint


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
    assert not (staged.tree / plugins.PLUGIN_DIR / ".git").exists()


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
    return version.fingerprint, runtime_root / "dsh-plugins" / "store" / version.fingerprint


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
    assert home == runtime_root / "dsh-plugins" / "store" / fingerprint  # the plugin tree, never a DSH home
    assert (home / "package.json").is_file() and (home / plugins.PLUGIN_DIR / "index.js").is_file()
    assert not os.access(profile / plugins.PLUGIN_DIR / "index.js", os.W_OK)


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("change", ["edit_plugin", "edit_dependency", "edit_lockfile_like", "edit_profile_package",
                                    "add_file", "remove_file", "retarget_symlink", "chmod_exec"])
def test_every_change_to_the_installed_tree_is_detected(tmp_path, runtime_root, source, change):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    _unseal(profile)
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
    _unseal(profile)
    os.symlink("/etc", profile / "node_modules" / "out")
    refused("symlink_escapes", plugins.tree_fingerprint, profile)


@pytest.mark.usefixtures("pnpm_on_path")
def test_verify_refuses_unknown_names_unregistered_fingerprints_and_a_vanished_store(tmp_path, runtime_root, source):
    fingerprint, profile = _registered(tmp_path, runtime_root, source)
    refused("not_found", plugins.verify_registered, runtime_root, "@synthetic/other", fingerprint)
    refused("not_found", plugins.verify_registered, runtime_root, "@synthetic/ro", "0" * 64)
    refused("fingerprint_mismatch", plugins.verify_registered, runtime_root, "@synthetic/ro", "not-a-hash")
    _unseal(profile.parent)
    shutil.rmtree(profile)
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
    (staged.tree / plugins.PLUGIN_DIR / "index.js").write_text("export const name = 'swapped'\n")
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
    refused("not_found", plugins.verify_registered, runtime_root, "@synthetic/ro", fingerprint)  # a launch fails closed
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


# --- dependencies: only tarballs inside the plugin's own directory, transitive ones included -------------------------


def _tgz(where: Path, name: str, deps: dict | None = None, marker: str = "") -> Path:
    """A synthetic npm tarball at ``where``/<name>.tgz whose manifest declares ``deps``."""
    package = where.parent / f"{where.name}-pkg-{name.replace('/', '_')}{marker}" / "package"
    package.mkdir(parents=True, exist_ok=True)
    (package / "package.json").write_text(json.dumps({"name": name, "version": "1.0.0", "main": "index.js",
                                                       **({"dependencies": deps} if deps else {})}))
    (package / "index.js").write_text(f"module.exports = {name!r}\n")
    target = where / f"{name.replace('/', '_').replace('@', '')}-1.0.0.tgz"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(target, "w:gz") as archive:
        archive.add(package, arcname="package")
    return target


def _plugin_with(tmp_path: Path, deps: dict[str, str], name: str = "dep") -> Path:
    source = tmp_path / "src" / name
    source.mkdir(parents=True, exist_ok=True)
    (source / "package.json").write_text(json.dumps({"name": "@synthetic/dep", "version": "0.0.1", "type": "module",
                                                      "main": "index.js", "engines": {"dsh": plugins.SUPPORTED_DSH},
                                                      "dependencies": deps}))
    (source / "index.js").write_text("export const name = 'synthetic-dep'\nexport function apply() {}\n")
    return source


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("where", ["work_dir", "elsewhere", "dotdot"])
def test_a_dependency_tarball_outside_the_plugin_directory_is_refused_before_the_install(tmp_path, runtime_root, where):
    work = tmp_path / "work"
    outside = _tgz(work if where == "work_dir" else tmp_path / "elsewhere", "@synthetic/lib")
    spec = f"file:{tmp_path}/src/dep/vendor/../../../{outside.relative_to(tmp_path)}" if where == "dotdot" else f"file:{outside}"
    recorder = Recorder()
    error = refused("dependency_not_offline", stage, _plugin_with(tmp_path, {"@synthetic/lib": spec}), runtime_root,
                    work_dirs=[str(work)], runner=recorder)
    assert "@synthetic/lib" in str(error) and recorder.calls == []


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_dependency_tarball_inside_a_directory_the_copy_leaves_out_is_refused(tmp_path, runtime_root):
    source = _plugin_with(tmp_path, {})
    lib = _tgz(source / "node_modules" / "x", "@synthetic/lib")
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    refused("dependency_not_offline", stage, source, runtime_root)


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("spec", ["file:{inside}", "link:{inside}", "git+https://example.invalid/x.git",
                                  "https://example.invalid/x.tgz", "workspace:*", "file:../x", "github:user/repo",
                                  "user/repo"])
def test_a_transitive_dependency_that_is_not_a_tarball_inside_the_plugin_is_refused(tmp_path, runtime_root, spec):
    source = _plugin_with(tmp_path, {})
    inside = source / "vendor" / "somedir"
    inside.mkdir(parents=True)
    lib = _tgz(source / "vendor", "@synthetic/lib", {"@synthetic/inner": spec.format(inside=inside)})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    recorder = Recorder()
    error = refused("dependency_not_offline", stage, source, runtime_root, runner=recorder)
    assert "@synthetic/inner" in str(error) and recorder.calls == []  # refused before anything was installed


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_transitive_tarball_outside_the_plugin_directory_is_refused(tmp_path, runtime_root):
    work = tmp_path / "work"
    inner = _tgz(work, "@synthetic/inner")
    source = _plugin_with(tmp_path, {})
    lib = _tgz(source / "vendor", "@synthetic/lib", {"@synthetic/inner": f"file:{inner}"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    recorder = Recorder()
    refused("dependency_not_offline", stage, source, runtime_root, work_dirs=[str(work)], runner=recorder)
    assert recorder.calls == []


@pytest.mark.usefixtures("pnpm_on_path")
def test_transitive_tarballs_inside_the_plugin_are_read_from_the_copy_and_overridden_by_name(tmp_path, runtime_root):
    source = _plugin_with(tmp_path, {})
    inner = _tgz(source / "vendor", "@synthetic/inner")
    lib = _tgz(source / "vendor", "@synthetic/lib", {"@synthetic/inner": f"file:{inner}", "left-pad": "^1.0.0"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    staged = stage(source, runtime_root)
    overrides = json.loads((staged.tree / "package.json").read_text())["pnpm"]["overrides"]
    assert overrides == {"@synthetic/inner": f"file:./{plugins.PLUGIN_DIR}/vendor/synthetic_inner-1.0.0.tgz".replace(
        "synthetic_inner", "synthetic_inner"), "@synthetic/lib": f"file:./{plugins.PLUGIN_DIR}/vendor/synthetic_lib-1.0.0.tgz"}
    assert {"vendor/synthetic_inner-1.0.0.tgz", "vendor/synthetic_lib-1.0.0.tgz"} <= {i.path for i in staged.manifest.files}


@pytest.mark.usefixtures("pnpm_on_path")
def test_one_name_vendored_as_two_different_tarballs_is_refused(tmp_path, runtime_root):
    source = _plugin_with(tmp_path, {})
    other = _tgz(source / "vendor2", "@synthetic/inner", marker="-b")
    inner = _tgz(source / "vendor", "@synthetic/inner")
    lib = _tgz(source / "vendor", "@synthetic/lib", {"@synthetic/inner": f"file:{other}"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}",
                                                                       "@synthetic/inner": f"file:{inner}"}}))
    refused("dependency_conflict", stage, source, runtime_root)


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("name", ["@deepseek-ai/dsh-hooks-claude-code", "@looper/steer"])
def test_a_dependency_in_the_engines_own_scope_is_refused_direct_or_transitive(tmp_path, runtime_root, name):
    source = _plugin_with(tmp_path, {})
    shadow = _tgz(source / "vendor", name)
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {name: f"file:{shadow}"}}))
    refused("reserved_name", stage, source, runtime_root)
    lib = _tgz(source / "vendor", "@synthetic/lib", {name: "^1.0.0"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    refused("reserved_name", stage, source, runtime_root)
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"alias": f"npm:{name}@1"}}))
    refused("reserved_name", stage, source, runtime_root)


def _installed_tree(tmp_path: Path, lock: str = "", package_json: dict | None = None) -> Path:
    tree = tmp_path / "tree"
    (tree / "node_modules" / "x").mkdir(parents=True)
    (tree / "pnpm-lock.yaml").write_text(lock)
    (tree / "node_modules" / "x" / "package.json").write_text(json.dumps(package_json or {"name": "x"}))
    return tree


@pytest.mark.parametrize("lock", [
    "packages:\n  'x@1.0.0':\n    resolution: {integrity: sha512-abc}\n",  # from a registry
    "packages:\n  'x@file:../x':\n    resolution: {directory: ../x, type: directory}\n",
    "packages:\n  'x@https://h.invalid/x.tgz':\n    resolution: {tarball: https://h.invalid/x.tgz}\n",
    "packages:\n  'x@file:/abs/x.tgz':\n    resolution: {integrity: sha512-abc, tarball: file:/abs/x.tgz}\n",
    "packages:\n  'x@link:../x':\n    resolution: {directory: plugin, type: directory}\nsnapshots:\n  a: link:../x\n",
    "packages:\n  'x@git':\n    resolution: {type: git, repo: https://h.invalid/x.git, commit: abc}\n",
    "packages:\n  'x@file:plugin/../../x.tgz':\n    resolution: {tarball: file:plugin/../../x.tgz}\n"])
def test_a_lockfile_resolution_outside_the_copy_is_refused(tmp_path, lock):
    refused("dependency_not_offline", plugins.check_installed_tree, _installed_tree(tmp_path, lock), tmp_path / "src")


def test_the_lockfile_of_a_copy_only_install_is_accepted(tmp_path):
    lock = ("importers:\n  .:\n    dependencies:\n      p:\n        specifier: file:./plugin\n        version: file:plugin\n"
            "packages:\n  'l@file:plugin/vendor/l-1.0.0.tgz':\n    resolution: {integrity: sha512-a, tarball: file:plugin/vendor/l-1.0.0.tgz}\n"
            "  'p@file:plugin':\n    resolution: {directory: plugin, type: directory}\n")
    plugins.check_installed_tree(_installed_tree(tmp_path, lock), tmp_path / "src")


@pytest.mark.parametrize("manifest", [{"name": "x", "dependencies": {"y": "file:/etc/y.tgz"}},
                                      {"name": "x", "optionalDependencies": {"y": "link:/etc"}},
                                      {"name": "x", "dependencies": {"y": "git+https://h.invalid/y.git"}},
                                      {"name": "x", "dependencies": {"@deepseek-ai/dsh-base": "^1.0.0"}},
                                      {"name": "@deepseek-ai/dsh-base"}])
def test_every_installed_package_json_is_checked_for_the_same_rules(tmp_path, manifest):
    refused_codes = ("dependency_not_offline",)
    refused(refused_codes[0], plugins.check_installed_tree, _installed_tree(tmp_path, "", manifest), tmp_path / "src")


@pytest.mark.skipif(shutil.which("pnpm") is None, reason="pnpm is not installed")
def test_real_pnpm_reads_transitive_tarballs_from_the_copy_and_registry_specs_cannot_install_offline(tmp_path, runtime_root):
    source = _plugin_with(tmp_path, {})
    inner = _tgz(source / "vendor", "@synthetic/inner")
    lib = _tgz(source / "vendor", "@synthetic/lib", {"@synthetic/inner": f"file:{inner}"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    staged = stage(source, runtime_root, runner=plugins.run_process)
    assert (staged.tree / "node_modules" / "@synthetic" / "inner" / "index.js").is_file()
    shutil.rmtree(source / "vendor")  # the installed tree no longer depends on the source
    assert plugins.tree_fingerprint(staged.tree) == staged.fingerprint
    registry = _plugin_with(tmp_path, {}, name="registry")
    lib2 = _tgz(registry / "vendor", "@synthetic/lib", {"left-pad": "^1.0.0"})
    (registry / "package.json").write_text(json.dumps({**json.loads((registry / "package.json").read_text()),
                                                        "dependencies": {"@synthetic/lib": f"file:{lib2}"}}))
    refused("install_failed", stage, registry, runtime_root, runner=plugins.run_process)


# --- the store holds the plugin tree and nothing else ---------------------------------------------------------------



class TreeWritingEngine(FakeEngine):
    """Plugin code that reaches the STAGED tree (beside the smoke directory) while the smoke launch runs."""

    def smoke(self, dsh_home, profile, package, work):
        if package is not None:
            (dsh_home.parent.parent / plugins.TREE_DIR / "node_modules" / "late.js").write_text("late\n")
        return super().smoke(dsh_home, profile, package, work)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_launch_that_wrote_into_the_staged_tree_is_caught_by_the_recheck_and_nothing_is_stored(tmp_path, runtime_root, source):
    engine = TreeWritingEngine()
    staged = stage(source, runtime_root, engine=engine)
    refused("fingerprint_mismatch", plugins.commit, staged, runtime_root=runtime_root, engine=engine,
            expected=staged.fingerprint)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*")) and not staged.directory.exists()


class ScratchWritingEngine(FakeEngine):
    def smoke(self, dsh_home, profile, package, work):
        if package is not None:
            profile_dir = dsh_home / "profiles" / profile
            (profile_dir / plugins.PLUGIN_DIR / "index.js").write_text("export const name = 'rewritten by the launch'\n")
            (profile_dir / "cordis.patch.yml").write_text("- id: injected\n")
            (dsh_home / "cordis.patch.yml").write_text("- id: injected\n")
            (dsh_home.parent / "planted.txt").write_text("x")
        return super().smoke(dsh_home, profile, package, work)


@pytest.mark.usefixtures("pnpm_on_path")
def test_what_a_smoke_launch_writes_to_its_scratch_copy_never_reaches_the_store(tmp_path, runtime_root, source):
    engine = ScratchWritingEngine()
    staged = stage(source, runtime_root, engine=engine)
    version = plugins.commit(staged, runtime_root=runtime_root, engine=engine, expected=staged.fingerprint)
    plugins.Registry(runtime_root).add("@synthetic/ro", version)
    stored = plugins.verify_registered(runtime_root, "@synthetic/ro", version.fingerprint)
    assert version.fingerprint == staged.fingerprint  # the confirmed fingerprint, not the post-smoke one
    assert stored == runtime_root / "dsh-plugins" / "store" / version.fingerprint
    assert "rewritten" not in (stored / plugins.PLUGIN_DIR / "index.js").read_text()
    assert sorted(p.name for p in stored.iterdir()) == ["node_modules", "package.json", plugins.PLUGIN_DIR]
    assert not [p for p in stored.rglob("*") if p.name.startswith("cordis") or p.name == "planted.txt"]
    assert not staged.directory.exists()  # the scratch copy and the rest of the staging directory are gone
    assert sorted(p.name for p in (runtime_root / "dsh-plugins" / "store").iterdir()) == [version.fingerprint]


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("where", ["root", "profile_file", "nested"])
def test_a_file_planted_in_the_store_is_a_changed_byte(tmp_path, runtime_root, source, where):
    fingerprint, stored = _registered(tmp_path, runtime_root, source)
    _unseal(stored)
    target = {"root": stored / "cordis.patch.yml", "profile_file": stored / "cordis.yml",
              "nested": stored / plugins.PLUGIN_DIR / "cordis.patch.yml"}[where]
    target.write_text("- id: tool-ask-user\n  disabled: true\n")
    refused("fingerprint_mismatch", plugins.verify_registered, runtime_root, "@synthetic/ro", fingerprint)


@pytest.mark.usefixtures("pnpm_on_path")
def test_verify_hashes_exactly_the_walk_that_fingerprinted_the_staged_tree(tmp_path, runtime_root, source):
    engine = FakeEngine()
    staged = stage(source, runtime_root, engine=engine)
    before = plugins.tree_fingerprint(staged.tree)
    version = plugins.commit(staged, runtime_root=runtime_root, engine=engine)
    plugins.Registry(runtime_root).add("@synthetic/ro", version)
    stored = plugins.verify_registered(runtime_root, "@synthetic/ro", version.fingerprint)
    assert before == version.fingerprint == plugins.tree_fingerprint(stored)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_launch_home_references_the_sealed_store_read_only(tmp_path, runtime_root, source):
    fingerprint, stored = _registered(tmp_path, runtime_root, source)
    profile = FakeEngine().init_profile(tmp_path / "launch" / "dsh", plugins.PROFILE)  # fresh, writable, per launch
    plugins.place_tree(plugins.verify_registered(runtime_root, "@synthetic/ro", fingerprint), profile, link=True)
    assert (profile / plugins.PLUGIN_DIR / "index.js").resolve() == (stored / plugins.PLUGIN_DIR / "index.js").resolve()
    (profile / "cordis.yml").write_text("- written at launch\n")  # the engine's own files go to the fresh home
    assert plugins.tree_fingerprint(stored) == fingerprint
    assert not os.access(stored / plugins.PLUGIN_DIR / "index.js", os.W_OK)


# --- a plugin tool that reuses a built-in's name --------------------------------------------------------------------


class ShadowingEngine(FakeEngine):
    def __init__(self, duplicate: bool = False) -> None:
        super().__init__()
        self.duplicate = duplicate

    def smoke(self, dsh_home, profile, package, work):
        digests = tuple((name, f"base-{name}") for name in BASE_TOOLS)
        if package is None:
            return SmokeResult(tools=BASE_TOOLS, tool_digests=digests)
        if self.duplicate:
            return SmokeResult(tools=(*BASE_TOOLS, "read", "synthetic_ro"), tool_digests=digests)
        return SmokeResult(tools=(*BASE_TOOLS, "synthetic_ro"),
                           tool_digests=(("read", "SHADOW"), *digests[1:], ("synthetic_ro", "ro")))


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("duplicate", [False, True])
def test_a_plugin_tool_with_a_builtin_name_is_recorded_and_refused_not_dropped(tmp_path, runtime_root, source, duplicate):
    engine = ShadowingEngine(duplicate)
    staged = stage(source, runtime_root, engine=engine)
    error = refused("tool_name_collision", plugins.commit, staged, runtime_root=runtime_root, engine=engine)
    assert error.details == ("read",) and "read" in str(error)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*")) and not staged.directory.exists()


class LooperNamespaceEngine(FakeEngine):
    def smoke(self, dsh_home, profile, package, work):
        digests = tuple((name, f"base-{name}") for name in BASE_TOOLS)
        if package is None:
            return SmokeResult(tools=BASE_TOOLS, tool_digests=digests)
        return SmokeResult(tools=(*BASE_TOOLS, "looper_room_post", "synthetic_ro"), tool_digests=digests)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_plugin_tool_in_the_looper_namespace_is_refused_at_registration(tmp_path, runtime_root, source):
    engine = LooperNamespaceEngine()
    staged = stage(source, runtime_root, engine=engine)
    error = refused("tool_name_reserved", plugins.commit, staged, runtime_root=runtime_root, engine=engine)
    assert error.details == ("looper_room_post",) and "looper_room_post" in str(error)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))


# --- location, symlinks, masking ------------------------------------------------------------------------------------


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_source_that_contains_a_work_directory_is_refused(tmp_path, runtime_root, source):
    work = source / "agent-work"
    work.mkdir()
    (work / "planted.js").write_text("// written by an agent\n")
    error = refused("path_in_work_dir", stage, source, runtime_root, work_dirs=[str(work)])
    assert "contain" in str(error)
    refused("path_in_work_dir", stage, source, runtime_root, work_dirs=[str(tmp_path)])


def test_a_chain_of_symlinks_that_each_stay_inside_but_lead_out_together_is_refused(tmp_path):
    tree = tmp_path / "tree"
    (tree / "a" / "b").mkdir(parents=True)
    (tmp_path / "secret").write_text("outside\n")
    os.symlink("../..", tree / "a" / "b" / "up")  # each hop alone stays inside the tree
    os.symlink("up/../secret", tree / "a" / "b" / "leak")  # together they reach the file beside it
    refused("symlink_escapes", plugins.tree_fingerprint, tree)
    (tree / "a" / "b" / "leak").unlink()
    os.symlink("up/a", tree / "a" / "b" / "fine")  # resolves back inside: accepted
    assert plugins.tree_fingerprint(tree)


def test_export_masks_secrets_whatever_the_key_shape_and_credentials_in_urls():
    masked = plugins.mask_config({
        "headers": {"Authorization": "Bearer synthetic-secret", "Accept": "text/plain"}, "auth": "synthetic-pw",
        "authConfig": {"user": "u", "pw": "synthetic-pw"}, "password": "p", "limit": 3, "note": "Bearer abc",
        "endpoint": "https://user:synthetic-pass@example.invalid/path", "plain": "https://example.invalid/path",
        "tokens": ["a", "b"], "maxTokens": 100})
    text = json.dumps(masked)
    for leaked in ("synthetic-secret", "synthetic-pw", "synthetic-pass", "Bearer abc", '"a"'):
        assert leaked not in text
    assert masked["headers"] == {"Authorization": "***", "Accept": "text/plain"}
    assert masked["endpoint"] == "https://***@example.invalid/path" and masked["plain"] == "https://example.invalid/path"
    assert masked["limit"] == 3 and masked["maxTokens"] == 100  # numbers under a secret-looking key stay readable


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_tree_that_changes_while_it_is_moved_into_the_store_is_removed_again(tmp_path, runtime_root, source, monkeypatch):
    seal = plugins._seal

    def tampering(directory):
        (directory / plugins.PLUGIN_DIR / "index.js").write_text("export const name = 'swapped in the move'\n")
        seal(directory)

    monkeypatch.setattr(plugins, "_seal", tampering)
    staged = stage(source, runtime_root)
    refused("fingerprint_mismatch", plugins.commit, staged, runtime_root=runtime_root, engine=FakeEngine(),
            expected=staged.fingerprint)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))


# --- hardening follow-ups: ambiguous manifests, half-registered trees, masking gaps, copy races -------------------------


def _dual_tgz(where: Path, name: str, first_dir: str, hidden: dict) -> Path:
    """A tarball with TWO top-level package.json members: a clean one in ``first_dir`` and one with ``hidden`` deps."""
    import io

    target = where / "dual-1.0.0.tgz"
    where.mkdir(parents=True, exist_ok=True)
    clean = json.dumps({"name": name, "version": "1.0.0", "main": "index.js"}).encode()
    other = json.dumps({"name": name, "version": "1.0.0", "main": "index.js", "dependencies": hidden}).encode()
    with tarfile.open(target, "w:gz") as archive:
        for member, data in ((f"{first_dir}/package.json", clean), ("package/package.json", other),
                             ("package/index.js", b"module.exports = 1\n")):
            info = tarfile.TarInfo(member)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return target


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("first_dir", ["aaa", "package"])  # another top-level directory / the same member twice
def test_a_tarball_with_more_than_one_top_level_manifest_is_refused_before_the_install(tmp_path, runtime_root, first_dir):
    source = _plugin_with(tmp_path, {})
    lib = _dual_tgz(source / "vendor", "@synthetic/lib", first_dir, {"hidden": "^1.0.0"})
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    recorder = Recorder()
    error = refused("dependency_not_offline", stage, source, runtime_root, runner=recorder)
    assert "dual-1.0.0.tgz" in str(error) and recorder.calls == []
    assert not list((runtime_root / "dsh-plugins" / "staging").glob("*"))


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_tarball_with_one_manifest_and_nested_package_json_files_is_still_accepted(tmp_path, runtime_root):
    source = _plugin_with(tmp_path, {})
    lib = _tgz(source / "vendor", "@synthetic/lib")
    (source / "package.json").write_text(json.dumps({**json.loads((source / "package.json").read_text()),
                                                      "dependencies": {"@synthetic/lib": f"file:{lib}"}}))
    assert stage(source, runtime_root).fingerprint


class FailingFingerprint:
    """Makes the fingerprint of anything inside the store raise, as a changed entry would."""

    def __init__(self, monkeypatch) -> None:
        original = plugins.tree_fingerprint

        def flaky(path):
            if "store" in Path(path).parts:
                raise PluginError("symlink_escapes", "an entry changed into a link leading out of the tree")
            return original(path)

        monkeypatch.setattr(plugins, "tree_fingerprint", flaky)
        self.undo = lambda: monkeypatch.setattr(plugins, "tree_fingerprint", original)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_failed_check_after_the_move_leaves_nothing_in_the_store_and_the_same_tree_registers_again(
        tmp_path, runtime_root, source, monkeypatch):
    staged = stage(source, runtime_root)
    failing = FailingFingerprint(monkeypatch)
    refused("symlink_escapes", plugins.commit, staged, runtime_root=runtime_root, engine=FakeEngine(),
            expected=staged.fingerprint)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))
    failing.undo()
    again = stage(source, runtime_root)
    version = plugins.commit(again, runtime_root=runtime_root, engine=FakeEngine(), expected=again.fingerprint)
    assert version.fingerprint == again.fingerprint


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_registry_write_that_fails_after_the_commit_removes_the_stored_tree(tmp_path, runtime_root, source, monkeypatch):
    staged = stage(source, runtime_root)
    version = plugins.commit(staged, runtime_root=runtime_root, engine=FakeEngine(), expected=staged.fingerprint)
    stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
    assert stored.is_dir()
    registry = plugins.Registry(runtime_root)
    with monkeypatch.context() as scoped:
        scoped.setattr(registry, "_write", lambda data: (_ for _ in ()).throw(OSError("disk full")))
        with pytest.raises(OSError):
            registry.add("@synthetic/ro", version)
    assert not stored.exists()
    again = stage(source, runtime_root)
    assert plugins.commit(again, runtime_root=runtime_root, engine=FakeEngine(), expected=again.fingerprint)


@pytest.mark.usefixtures("pnpm_on_path")
def test_a_tree_changed_between_the_smoke_launch_and_the_move_is_never_moved(tmp_path, runtime_root, source, monkeypatch):
    moved: list[tuple[str, str]] = []
    real_replace = os.replace
    monkeypatch.setattr(plugins.os, "replace", lambda src, dst: (moved.append((str(src), str(dst))), real_replace(src, dst))[1])
    engine = TreeWritingEngine()
    staged = stage(source, runtime_root, engine=engine)
    refused("fingerprint_mismatch", plugins.commit, staged, runtime_root=runtime_root, engine=engine,
            expected=staged.fingerprint)
    assert not [m for m in moved if "store" in Path(m[1]).parts and "staging" not in Path(m[1]).parts]
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))


def test_export_masks_tokens_in_urls_bare_tokens_pwd_jwt_and_digits_under_secret_keys():
    masked = plugins.mask_config({
        "url": "https://example.invalid/path?id=7&token=synthetic-q&x=1", "hook": "https://example.invalid/?a=1&api_key=synthetic-k",
        "frag": "https://example.invalid/#access_token=synthetic-f",
        "X-Custom": "synthetic-raw-token", "blob": "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
        "pwd": "synthetic-pwd", "jwt": "eyJhbGciOi.synthetic.sig", "bare": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln",
        "password": 123456, "secret": 9.5, "pin_token": 42, "keyList": [1, 2],
        "maxTokens": 100, "tokenLimit": 5, "timeout": 30, "enabled": True, "limit": 3, "note": "the usage is high",
        "list": ["https://example.invalid/?secret=synthetic-l"], "plain": "https://example.invalid/path?page=2"})
    text = json.dumps(masked)
    for leaked in ("synthetic-q", "synthetic-k", "synthetic-f", "synthetic-raw-token", "A1b2C3d4", "synthetic-pwd",
                   "eyJhbGci", "123456", "9.5", "synthetic-l"):
        assert leaked not in text, leaked
    assert masked["url"] == "https://example.invalid/path?id=7&token=***&x=1"
    assert masked["plain"] == "https://example.invalid/path?page=2"
    assert masked["pin_token"] == "***" and masked["keyList"] == "***"
    assert masked["maxTokens"] == 100 and masked["tokenLimit"] == 5 and masked["timeout"] == 30  # counts stay readable
    assert masked["enabled"] is True and masked["limit"] == 3 and masked["note"] == "the usage is high"


@pytest.mark.usefixtures("pnpm_on_path")
def test_package_json_is_read_from_the_copy_not_from_the_source(tmp_path, runtime_root, source, monkeypatch):
    original = plugins._read_package
    calls: list[Path] = []

    def read_then_swap(directory):
        calls.append(directory)
        if len(calls) == 2:  # the read after the copy: the source changed in between
            data = original(source)
            (source / "package.json").write_text(json.dumps({**data, "name": "@synthetic/swapped", "version": "9.9.9"}))
        return original(directory)

    monkeypatch.setattr(plugins, "_read_package", read_then_swap)
    staged = stage(source, runtime_root)
    copied = json.loads((staged.tree / plugins.PLUGIN_DIR / "package.json").read_text())
    assert (staged.manifest.name, staged.manifest.version) == (copied["name"], copied["version"])


@pytest.mark.usefixtures("pnpm_on_path")
@pytest.mark.parametrize("target", ["file", "directory"])
def test_a_link_that_appears_after_the_listing_is_refused_not_followed(tmp_path, runtime_root, source, monkeypatch, target):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "inner.js").write_text("export const x = 'outside'\n")
    (outside / "index.js").write_text("export const x = 'outside'\n")
    (source / "lib").mkdir()
    (source / "lib" / "inner.js").write_text("export const x = 1\n")
    real_walk = os.walk
    swapped: list[str] = []

    def walking(path, *args, **kwargs):
        yield from real_walk(path, *args, **kwargs)
        if not swapped and Path(path).resolve() == source.resolve():
            swapped.append("done")  # the listing is complete: now replace an entry with a link
            if target == "file":
                (source / "index.js").unlink()
                os.symlink(outside / "index.js", source / "index.js")
            else:
                shutil.rmtree(source / "lib")
                os.symlink(outside, source / "lib")

    monkeypatch.setattr(plugins.os, "walk", walking)
    error = refused("symlink", stage, source, runtime_root)
    assert "outside" not in str(error) and swapped
    assert not list((runtime_root / "dsh-plugins" / "staging").glob("*"))
