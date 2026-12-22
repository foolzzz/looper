"""The slice's acceptance script: a Worker run with an Agent Profile plugin on the installed ``dsh --profile`` (opt-in).

Run with LOOPER_TEST_INSTALLED_DSH=1 and the exact DSH this release pins. The model endpoint is a loopback stand-in that
scripts one plugin tool call and then an answer: no real model, no network, a synthetic key. A plugin is registered by
the real engine, planned into a Worker launch (``SdkRun.launch`` plans it), run to its answer, and the script asserts

1. the plugin tool is in the first request's tool list and is called exactly once;
2. the step's output is recorded and readable the way the Planner reads a Worker's result;
3. the launch manifest records the plugin's name and fingerprint;

and, negative: one changed byte in the registered plugin refuses the launch with zero model requests.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import dsh_plugins as plugins
from looper.agents.engine_options import EngineOptions
from looper.agents.profile_registry import RuntimeSpec
from looper.agents.runtimes import RuntimeUnsupported, dsh_sdk_composition as sdk, dsh_sdk_launch as launch
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from looper.agents.runtimes.dsh_sdk.worker import SdkRun
from tests.dsh_installed_stand_in import MessagesServer, tool
from tests.test_dsh_plugins import _unseal

pytestmark = [pytest.mark.installed, pytest.mark.skipif(os.environ.get("LOOPER_TEST_INSTALLED_DSH") != "1",
                                reason="Installed dsh verification requires LOOPER_TEST_INSTALLED_DSH=1")]
FIXTURES = Path(__file__).parent / "fixtures" / "dsh_plugins"
ANSWER = "ACCEPTANCE-ANSWER-OK"


@pytest.fixture
def installation(tmp_path, monkeypatch):
    executable, node = shutil.which("dsh"), shutil.which("node")
    if not executable or not node or not shutil.which("pnpm"):
        pytest.skip("GAP: installed dsh, pnpm and Node are required; no replacement/download")
    engine = plugins.DshEngine(executable=executable)
    if engine.version() != plugins.SUPPORTED_DSH:
        pytest.skip(f"GAP: exact dsh {plugins.SUPPORTED_DSH} unavailable; no substitution")
    # The sdk transport resolves node from the service PATH only.
    monkeypatch.setenv("PATH", os.pathsep.join(dict.fromkeys((
        str(Path(node).parent),
        str(Path(shutil.which("pnpm") or "").parent),
        os.defpath,
    ))))
    previous = set_capability(SdkCapability(composition_ready=True))
    manager = SessionManager(tmp_path / "runtime", ceiling=1, executable=executable)
    yield SimpleNamespace(executable=executable, engine=engine, manager=manager, root=tmp_path / "runtime")
    manager.close()
    set_capability(previous)


def register(tmp_path, installation) -> plugins.Version:
    source = tmp_path / "src" / "ro"
    shutil.copytree(FIXTURES / "ro", source)
    staged = plugins.stage(source, runtime_root=installation.root, work_dirs=[], engine=installation.engine)
    version = plugins.commit(staged, runtime_root=installation.root, engine=installation.engine,
                             expected=staged.fingerprint)
    plugins.Registry(installation.root).add(staged.manifest.name, version)
    return version


def worker_run(tmp_path, installation, version, base_url) -> SdkRun:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    entry = {"id": "ro", "name": "@synthetic/ro", "version": version.version, "fingerprint": version.fingerprint,
             "config": {}}
    profile = SimpleNamespace(name="p", runtime=RuntimeSpec("rt", "dsh", "dsh"),
                              engine_options=EngineOptions.parse({"dsh_plugins": [entry]}))
    session_id = "wacceptance0001"

    async def plan() -> launch.LaunchPlan:
        return await asyncio.to_thread(
            launch.plan_launch, profile=profile, role="worker", runtime_root=installation.root, switch_on=True,
            room_on=False, engine=installation.engine, root=installation.manager.session_path(session_id),
            route="deepseek-official", model="deepseek-flash", base_url=base_url, workspace=workspace,
            binding={sdk.KEY_ENV: "synthetic-offline-key"}, inherited={"PATH": os.environ["PATH"], "LANG": "C"},
            settings={"TZ": "UTC"}, max_requests=6, system_prompt="You are a Worker.")

    return SdkRun(manager=installation.manager, composition=None, planner=plan, session_id=session_id,
                  cwd=str(workspace), route="deepseek-official", model="deepseek-flash", effort="high",
                  executable=installation.executable, max_turns=6, timeout_s=90)


async def run_to_the_end(handle: SdkRun, prompt: str = "use the plugin tool, then answer") -> list[dict]:
    await handle.launch()
    await handle.channel.start(prompt)
    events = [event async for event in handle.channel.events()]
    await handle.wait()
    await handle.end()
    return events


def test_a_worker_run_calls_the_plugin_tool_once_and_records_the_manifest(tmp_path, installation):
    version = register(tmp_path, installation)
    with MessagesServer([[tool("synthetic_ro", {})], [ANSWER]]) as server:
        handle = worker_run(tmp_path, installation, version, server.url)
        events = asyncio.run(run_to_the_end(handle))
    # (1) the plugin tool is in the first request's tool list (the pinned set plus exactly the recorded tool) and
    # is called exactly once: the second request carries its result
    first = [t["name"] for t in server.requests[0]["body"]["tools"]]
    assert sorted(first) == sorted((*sdk.WORKER_TOOLS, "synthetic_ro")), first
    assert len(server.requests) == 2
    calls = [e["message"]["content"][0] for e in events
             if e["type"] == "assistant" and e["message"]["content"][0]["type"] == "tool_use"]
    assert [c["name"] for c in calls] == ["synthetic_ro"]
    assert "FIXED-STRING-RO" in str(server.requests[1]["body"]["messages"])
    # (2) the output is recorded the way the Planner reads a Worker's result
    result = next(e for e in events if e["type"] == "result")
    assert result["is_error"] is False and result["result"] == ANSWER
    # (3) the launch manifest records the plugin's name and fingerprint
    [recorded] = handle.launch_record["dsh_plugin_launch"]["dsh_plugins"]
    assert recorded["name"] == "@synthetic/ro" and recorded["fingerprint"] == version.fingerprint


def test_one_changed_byte_in_the_registered_plugin_refuses_the_launch_with_zero_requests(tmp_path, installation):
    version = register(tmp_path, installation)
    store = installation.root / "dsh-plugins" / "store" / version.fingerprint
    target = next(path for path in sorted(store.rglob("index.js")) if "node_modules" not in path.parts)
    _unseal(store)
    target.write_text(target.read_text() + " ")
    with MessagesServer([[tool("synthetic_ro", {})], [ANSWER]]) as server:
        handle = worker_run(tmp_path, installation, version, server.url)
        with pytest.raises(RuntimeUnsupported, match="plugin_launch_refused"):
            asyncio.run(run_to_the_end(handle))
    assert server.requests == []
    assert not installation.manager.session_dir.exists() or not list(installation.manager.session_dir.iterdir())
