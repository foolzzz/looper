"""Plugin registration against the installed ``dsh`` and ``pnpm``: the four synthetic plugins, a fake local model endpoint.

Nothing here reaches the internet or uses a real key: the launch talks to a loopback endpoint with a synthetic key.
"""

from __future__ import annotations

import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from looper.agents import dsh_plugins as plugins
from looper.agents.dsh_plugins import PluginError

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]
FIXTURES = Path(__file__).parent / "fixtures" / "dsh_plugins"


@pytest.fixture
def engine():
    if not shutil.which("dsh") or not shutil.which("pnpm") or not shutil.which("node"):
        pytest.skip("GAP: installed dsh, pnpm and Node are required; no replacement/download")
    installed = plugins.DshEngine()
    if installed.version() != plugins.SUPPORTED_DSH:
        pytest.skip(f"GAP: exact dsh {plugins.SUPPORTED_DSH} unavailable; no substitution")
    return installed


@pytest.fixture
def runtime_root(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    return root


def register(source: Path, root: Path, engine) -> plugins.Version:
    staged = plugins.stage(source, runtime_root=root, work_dirs=[], engine=engine)
    return plugins.commit(staged, runtime_root=root, engine=engine, expected=staged.fingerprint)


@pytest.mark.parametrize("fixture,tool", [("ro", "synthetic_ro"), ("side", "synthetic_write")])
def test_a_launched_plugin_registers_its_tool(tmp_path_factory, runtime_root, engine, fixture, tool):
    source = tmp_path_factory.mktemp("plugin-src") / fixture
    shutil.copytree(FIXTURES / fixture, source)
    version = register(source, runtime_root, engine)
    assert version.tools == (tool,)
    plugins.Registry(runtime_root).add(f"@synthetic/{fixture}", version)
    assert plugins.verify_registered(runtime_root, f"@synthetic/{fixture}", version.fingerprint).is_dir()


def test_the_side_effect_plugin_does_not_run_its_tool_at_registration(tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "side"
    shutil.copytree(FIXTURES / "side", source)
    register(source, runtime_root, engine)
    assert not list(runtime_root.rglob("marker.txt"))


def test_a_plugin_that_prints_to_stdout_is_refused_and_nothing_is_stored(tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "bad"
    shutil.copytree(FIXTURES / "bad", source)
    with pytest.raises(PluginError) as caught:
        register(source, runtime_root, engine)
    assert caught.value.code == "stdout_polluted"
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))


def test_a_vendored_dependency_installs_offline_and_its_scripts_never_run(tmp_path, tmp_path_factory, runtime_root, engine):
    marker = tmp_path / "MARK"
    library = tmp_path / "libsrc" / "package"
    library.mkdir(parents=True)
    (library / "package.json").write_text(json.dumps({
        "name": "@synthetic/lib", "version": "1.0.0", "type": "module", "main": "index.js",
        "scripts": {"postinstall": f"node -e \"require('fs').writeFileSync('{marker}','lib')\""}}))
    (library / "index.js").write_text("export default (n) => n % 2 === 1\n")
    source = tmp_path_factory.mktemp("plugin-src") / "dep"
    tarball = source / "vendor" / "synthetic-lib-1.0.0.tgz"  # a dependency tarball ships inside the plugin's directory
    tarball.parent.mkdir(parents=True)
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(library, arcname="package")
    (source / "package.json").write_text(json.dumps({
        "name": "@synthetic/dep", "version": "0.0.1", "type": "module", "main": "index.js",
        "engines": {"dsh": plugins.SUPPORTED_DSH}, "dependencies": {"@synthetic/lib": f"file:{tarball}"},
        "scripts": {"postinstall": f"node -e \"require('fs').writeFileSync('{marker}','own')\""}}))
    (source / "index.js").write_text(
        "import odd from '@synthetic/lib'\nexport const name = 'synthetic-dep'\nexport const inject = ['tools']\n"
        "export function apply(ctx) {\n  ctx.tools.register({ name: 'synthetic_dep', description: 'dependency plugin',\n"
        "    parameters: { type: 'object', properties: {}, additionalProperties: false },\n"
        "    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },\n"
        "    async execute() { return 'odd(3)=' + odd(3) } })\n}\n")
    version = register(source, runtime_root, engine)
    assert version.tools == ("synthetic_dep",)  # it loaded, so the dependency resolved from the installed tree
    assert not marker.exists()  # neither the package's nor its dependency's script ran


# --- the sealed store: a launch from a fresh home that references it read-only --------------------------------------


def _unseal(path: Path) -> None:
    for current, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            item = Path(current) / name
            if not item.is_symlink():
                item.chmod(item.stat().st_mode | 0o200)
    path.chmod(path.stat().st_mode | 0o200)


def launch_from_store(tmp: Path, root: Path, engine, name: str, version: plugins.Version, tag: str,
                      with_plugin: bool = True):
    """What a real launch does: verify, then a FRESH writable DSH home whose profile references the sealed tree."""
    tree = plugins.verify_registered(root, name, version.fingerprint)
    scratch = tmp / f"launch-{tag}"
    work = scratch / "work"
    work.mkdir(parents=True)
    profile = engine.init_profile(scratch / "dsh", plugins.PROFILE)
    if with_plugin:
        plugins.place_tree(tree, profile, link=True)
    env = plugins.clean_environment(scratch / "home", {"DSH_HOME": str(scratch / "dsh"),
                                                       "DSH_AGENTS_HOME": str(scratch / "agents"),
                                                       plugins._KEY_ENV: "smoke-synthetic-key"})
    with plugins._Endpoint() as endpoint:
        patch = scratch / "patch.json"
        patch.write_text(json.dumps(plugins._smoke_patch(endpoint.url, work, name if with_plugin else None)))
        result = plugins._launch(shutil.which("dsh"), plugins.PROFILE, patch, env, work, 60)
        return set(endpoint.tools), result, scratch


def test_a_launch_from_a_fresh_home_and_the_sealed_store_starts_without_writing_to_the_store(
        tmp_path, tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "ro"
    shutil.copytree(FIXTURES / "ro", source)
    version = register(source, runtime_root, engine)
    plugins.Registry(runtime_root).add("@synthetic/ro", version)
    tools, result, scratch = launch_from_store(tmp_path, runtime_root, engine, "@synthetic/ro", version, "sealed")
    assert result.error is None and not result.stdout_junk, result  # no EACCES: the engine wrote to the fresh home
    assert "synthetic_ro" in tools
    assert (scratch / "dsh" / "profiles" / plugins.PROFILE / "cordis.yml").is_file()
    assert plugins.verify_registered(runtime_root, "@synthetic/ro", version.fingerprint)  # the launch changed no byte
    assert not os.access(runtime_root / "dsh-plugins" / "store" / version.fingerprint / "plugin" / "index.js", os.W_OK)


def test_a_patch_file_planted_in_the_store_is_refused_and_has_no_effect_on_a_fresh_home(
        tmp_path, tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "ro"
    shutil.copytree(FIXTURES / "ro", source)
    version = register(source, runtime_root, engine)
    plugins.Registry(runtime_root).add("@synthetic/ro", version)
    stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
    before, _, _ = launch_from_store(tmp_path, runtime_root, engine, "@synthetic/ro", version, "before")
    _unseal(stored)
    for planted in (stored / "cordis.patch.yml", stored / "plugin" / "cordis.patch.yml"):
        planted.write_text("- id: tool-ask-user\n  disabled: true\n- id: present\n  disabled: true\n")
    with pytest.raises(PluginError) as caught:
        plugins.verify_registered(runtime_root, "@synthetic/ro", version.fingerprint)  # a launch does not start
    assert caught.value.code == "fingerprint_mismatch"
    # and even a launch that skipped the check would not read the planted files: the fresh home never sees them
    profile_dir = tmp_path / "bypass" / "dsh"
    fresh = engine.init_profile(profile_dir, plugins.PROFILE)
    plugins.place_tree(stored, fresh, link=True)
    assert not (fresh / "cordis.patch.yml").read_text().count("tool-ask-user")
    assert before >= {"synthetic_ro"}


def test_smoke_writes_outside_the_plugins_own_directory_do_not_reach_the_store(
        tmp_path, tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "side"
    shutil.copytree(FIXTURES / "side", source)
    version = register(source, runtime_root, engine)
    stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
    assert sorted(p.name for p in stored.iterdir()) == ["node_modules", "package.json", "plugin", "pnpm-lock.yaml"]
    assert not list(stored.rglob("cordis*"))
    assert plugins.tree_fingerprint(stored) == version.fingerprint


def test_a_plugin_tool_named_like_a_builtin_is_refused_with_the_name(tmp_path, tmp_path_factory, runtime_root, engine):
    source = tmp_path_factory.mktemp("plugin-src") / "shadow"
    shutil.copytree(FIXTURES / "shadow", source)
    with pytest.raises(PluginError) as caught:
        register(source, runtime_root, engine)
    assert caught.value.code == "tool_name_collision" and caught.value.details == ("read",)
    assert not list((runtime_root / "dsh-plugins" / "store").glob("*"))


def _vendor(root: Path, name: str, deps: dict | None = None) -> Path:
    package = root / f"{name.replace('/', '_')}-src" / "package"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": name, "version": "1.0.0", "type": "module",
                                                       "main": "index.js", **({"dependencies": deps} if deps else {})}))
    (package / "index.js").write_text("export default 'PLANTED'\n")
    tarball = root / f"{name.replace('/', '_').replace('@', '')}-1.0.0.tgz"
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(package, arcname="package")
    return tarball


def _plugin_depending_on(where: Path, deps: dict[str, str]) -> Path:
    source = where / "p"
    source.mkdir(parents=True)
    (source / "package.json").write_text(json.dumps({
        "name": "@synthetic/probe", "version": "0.0.1", "type": "module", "main": "index.js",
        "engines": {"dsh": plugins.SUPPORTED_DSH}, "dependencies": deps}))
    (source / "index.js").write_text("export const name = 'synthetic-probe'\nexport function apply() {}\n")
    return source


def test_dependencies_from_a_work_directory_or_the_engines_scope_are_refused_with_the_real_package_manager(
        tmp_path, runtime_root, engine):
    work = tmp_path / "work"
    in_work = _vendor(work, "@synthetic/lib")
    inner_dir = work / "inner"
    inner_dir.mkdir()
    (inner_dir / "package.json").write_text(json.dumps({"name": "inner", "version": "1.0.0", "main": "index.js"}))
    (inner_dir / "index.js").write_text("module.exports = 'TRANSITIVE'\n")
    outside = tmp_path / "vendor"
    outside.mkdir()
    with_dir = _vendor(outside, "@synthetic/lib", {"inner": f"file:{inner_dir}"})
    cases = [{"@synthetic/lib": f"file:{in_work}"}, {"@synthetic/lib": f"file:{with_dir}"}]
    for index, deps in enumerate(cases):
        source = _plugin_depending_on(tmp_path / f"case-{index}", deps)
        with pytest.raises(PluginError) as caught:
            plugins.stage(source, runtime_root=runtime_root, work_dirs=[str(work)], engine=engine)
        assert caught.value.code == "dependency_not_offline"
    assert not list((runtime_root / "dsh-plugins" / "staging").glob("*"))
