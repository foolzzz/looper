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
    tarball = tmp_path / "vendor" / "synthetic-lib-1.0.0.tgz"
    tarball.parent.mkdir()
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(library, arcname="package")
    source = tmp_path_factory.mktemp("plugin-src") / "dep"
    source.mkdir()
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
