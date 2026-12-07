"""The launch plan against an installed ``dsh`` (opt-in, no real model, no network).

Run with LOOPER_TEST_INSTALLED_DSH=1. A plugin is registered by the real engine, planned into a Worker launch, and the
installed ``dsh --dump-config`` shows it enabled next to the pinned sdk set, with the guard allowlist extended by exactly
its recorded tool.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import dsh_plugins as plugins
from looper.agents.engine_options import EngineOptions
from looper.agents.profile_registry import RuntimeSpec
from looper.agents.runtimes import dsh_sdk_composition as sdk, dsh_sdk_launch as launch
from tests.dsh_installed_stand_in import enabled_ids
from tests.test_dsh_sdk_composition_installed import PINNED_ENABLED, _parse_dump

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]
FIXTURES = Path(__file__).parent / "fixtures" / "dsh_plugins"


def test_the_planned_plugin_is_enabled_in_the_real_dsh_next_to_the_pinned_set(tmp_path):
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node or not shutil.which("pnpm"):
        pytest.skip("GAP: installed dsh, pnpm and Node are required; no replacement/download")
    engine = plugins.DshEngine()
    if engine.version() != plugins.SUPPORTED_DSH:
        pytest.skip(f"GAP: exact dsh {plugins.SUPPORTED_DSH} unavailable; no substitution")
    root = tmp_path / "runtime"
    root.mkdir()
    source = tmp_path / "src" / "ro"
    shutil.copytree(FIXTURES / "ro", source)
    staged = plugins.stage(source, runtime_root=root, work_dirs=[], engine=engine)
    version = plugins.commit(staged, runtime_root=root, engine=engine, expected=staged.fingerprint)
    plugins.Registry(root).add(staged.manifest.name, version)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    entry = {"id": "ro", "name": "@synthetic/ro", "version": version.version, "fingerprint": version.fingerprint,
             "config": {"limit": 3}}
    profile = SimpleNamespace(name="p", runtime=RuntimeSpec("rt", "dsh", "dsh"),
                              engine_options=EngineOptions.parse({"dsh_plugins": [entry]}))
    plan = launch.plan_launch(
        profile=profile, role="worker", runtime_root=root, switch_on=True, room_on=False, engine=engine,
        root=tmp_path / "process", route="deepseek-official", model="deepseek-flash", base_url="http://127.0.0.1:9",
        workspace=workspace, binding={"DEEPSEEK_API_KEY": "synthetic-offline-key"},
        inherited={"PATH": os.pathsep.join((str(Path(node).parent), os.defpath)), "LANG": "en_US.UTF-8"},
        settings={"TZ": "UTC"})
    composition = plan.composition
    dump = subprocess.run([*composition.argv(executable), "--dump-config"], env=composition.env, cwd=workspace,
                          capture_output=True, text=True, timeout=30)
    assert dump.returncode == 0, dump.stderr
    ids = enabled_ids(_parse_dump((executable, node), dump.stdout, tmp_path))
    assert ids == PINNED_ENABLED | {"ro"}, (sorted(ids - PINNED_ENABLED), sorted(PINNED_ENABLED - ids))
    assert composition.tools == (*sdk.WORKER_TOOLS, "synthetic_ro")
