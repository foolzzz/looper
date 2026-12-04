"""A Worker whose Agent Profile loads DSH plugins, on the sdk entry (experimental, default off).

The launch plan (``dsh_sdk_launch``) is a security boundary: this file drives it through the Worker's real launch
(``SdkWorkerRuntime.hosted_run`` then ``SdkRun.launch``) with a fake ``dsh --profile`` process, and asserts the slice's
acceptance on that path: the plugin tool is in the first request's tool list and is called once, the step's output is
read like any Worker's, the manifest names the plugin and its fingerprint, and one changed byte in the registered
plugin refuses the launch before any process starts. The installed-DSH version of the same run is
test_dsh_sdk_worker_installed.py. Each guard names the mutation that turns its test red.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from looper.agents import dsh_plugin_switch, dsh_plugins as plugins
from looper.agents.engine_options import EngineOptions
from looper.agents.runtimes import RuntimeUnsupported, dsh_sdk_launch
from looper.agents.runtimes.dsh_sdk import SdkCapability, SessionManager, set_capability
from looper.agents.runtimes.dsh_sdk import worker as sdk_worker
from tests.test_dsh_plugins import FakeEngine, _unseal, fresh_baseline  # noqa: F401
from tests.test_dsh_sdk_launch import ref, register
from tests.test_dsh_sdk_worker import (  # noqa: F401
    Setup,
    _clean_process_state,
    collect,
    result_of,
    setup,
)

PLUGIN_TOOLS = "bash,edit,glob,grep,read,write,synthetic_ro"


@pytest.fixture
def pnpm_stub(monkeypatch, tmp_path):
    """The package manager registration looks for (its install is the recording stand-in's)."""
    binary = tmp_path / "pnpm-bin" / "pnpm"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def switch(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(dsh_plugin_switch, "enabled", AsyncMock(side_effect=lambda: state["on"]))
    return state


def with_plugins(s: Setup, *entries):
    """A Worker launch whose Agent Profile loads ``entries``, run by an adapter whose engine is the stand-in."""
    s.runtime.plugin_engine = FakeEngine
    launch = s.launch("worker")
    profile = replace(launch.settings.profile, engine_options=EngineOptions.parse({"dsh_plugins": list(entries)}))
    return replace(launch, settings=replace(launch.settings, profile=profile))


def registered(s: Setup, tmp_path, fixture="ro"):
    s.manager.runtime_root.mkdir(parents=True, exist_ok=True)
    return register(tmp_path, s.manager.runtime_root, fixture)


def no_process_started(s: Setup) -> None:
    assert not s.prompt_log.exists()
    assert not s.manager.session_dir.exists() or not list(s.manager.session_dir.iterdir())


@pytest.mark.usefixtures("pnpm_stub", "switch")
class TestAcceptance:
    def test_the_plugin_tool_is_called_once_its_output_is_read_and_the_manifest_names_the_plugin(
            self, setup, tmp_path):
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        version = registered(s, tmp_path)
        launch = with_plugins(s, ref(version))

        async def main():
            handle = s.run(launch)
            events = await collect(handle)
            await handle.wait()
            return handle, events

        handle, events = asyncio.run(main())
        # (1) the plugin tool is in the request's tool list (the run would have been stopped otherwise) and is
        # called exactly once
        calls = [e["message"]["content"][0] for e in events
                 if e["type"] == "assistant" and e["message"]["content"][0]["type"] == "tool_use"]
        assert [c["name"] for c in calls] == ["synthetic_ro"]
        assert handle._composition.tools == (*PLUGIN_TOOLS.split(",")[:-1], "synthetic_ro")
        guard = next(item for row in handle._composition.patch for item in row.get("insert", [])
                     if item["id"] == "looper-dsh-guard")
        assert guard["config"]["allow"] == PLUGIN_TOOLS.split(",")  # the role's tools and exactly the recorded one
        # the process ran in the fresh profile the plan created, not the shipped sdk one
        assert s.profiles == [plugins.PROFILE]
        # (2) the step's output is recorded the way the Planner reads it
        result = result_of(events)
        assert result["is_error"] is False and "WORKER-OUTPUT-OK" in result["result"]
        # (3) the manifest in the launch record names the plugin and its fingerprint, never the configuration
        manifest = handle.launch_record["dsh_plugin_launch"]
        [recorded] = manifest["dsh_plugins"]
        assert recorded["name"] == "@synthetic/ro" and recorded["fingerprint"] == version.fingerprint
        assert recorded["tools"] == ["synthetic_ro"]
        assert manifest["patch_sha256"] == handle._composition.patch_sha256
        assert "limit" not in json.dumps(manifest)

    def test_one_changed_byte_in_the_registered_plugin_refuses_the_launch_before_any_process(
            self, setup, tmp_path):
        """Mutation: removing ``verify`` from ``plan_launch`` lets the changed plugin run."""
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        version = registered(s, tmp_path)
        launch = with_plugins(s, ref(version))
        store = s.manager.runtime_root / "dsh-plugins" / "store" / version.fingerprint
        target = next(path for path in sorted(store.rglob("index.js")) if "node_modules" not in path.parts)
        _unseal(store)
        target.write_text(target.read_text() + " ")

        async def main():
            handle = s.run(launch)  # the plan is made at launch: nothing is refused or started before it
            with pytest.raises(RuntimeUnsupported, match="sdk_worker_refused: plugin_launch_refused"):
                await handle.launch()

        asyncio.run(main())
        no_process_started(s)

    def test_the_switch_is_read_at_launch(self, setup, tmp_path, switch):
        """Mutation: planning with ``switch_on=True`` starts the plugin run with the switch off."""
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        launch = with_plugins(s, ref(registered(s, tmp_path)))
        handle = s.run(launch)
        switch["on"] = False  # the operator turned it off between the run being prepared and launched

        async def main():
            with pytest.raises(RuntimeUnsupported, match="switch_off"):
                await handle.launch()

        asyncio.run(main())
        no_process_started(s)

    def test_a_profile_that_names_an_unregistered_plugin_is_refused(self, setup, tmp_path):
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        version = registered(s, tmp_path)
        launch = with_plugins(s, ref(version, name="@synthetic/other"))

        async def main():
            with pytest.raises(RuntimeUnsupported, match="plugin_launch_refused"):
                await s.run(launch).launch()

        asyncio.run(main())
        no_process_started(s)

    def test_a_plugin_tool_that_the_process_does_not_offer_stops_the_run(self, setup, tmp_path):
        """The plugin's entry did not activate (its tool is missing from the first request): the same refusal as for
        any entry. Mutation: dropping the plugin tools from the composition's expected set makes the run pass with
        a tool set the plan did not allow."""
        s = setup("worker", "--tools", "bash,edit,glob,grep,read,write")
        launch = with_plugins(s, ref(registered(s, tmp_path)))

        async def main():
            handle = s.run(launch)
            events = await collect(handle)
            await handle.wait()
            return events

        events = asyncio.run(main())
        final = result_of(events)
        assert final["is_error"] is True and final["result"] == ""
        assert any("sdk_worker_refused: plugin_inactive" in e for e in final["errors"])

    def test_an_entry_that_did_not_activate_stops_the_process_before_any_prompt(self, setup, tmp_path):
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--stderr-line", "ro: did not activate")
        launch = with_plugins(s, ref(registered(s, tmp_path)))

        async def main():
            with pytest.raises(RuntimeUnsupported, match="plugin_inactive"):
                await s.run(launch).launch()

        asyncio.run(main())
        assert not s.prompt_log.exists()


class TestTheEntryAndDefaults:
    def test_the_entry_hook_is_open_only_while_the_sdk_worker_adapter_is_installed(self, tmp_path, monkeypatch):
        """Mutation: leaving ``open_entry`` out of ``install_worker`` (or not restoring it) turns this red."""
        from looper.agents.runtimes import ADAPTERS, dsh_runner

        monkeypatch.setitem(ADAPTERS, "dsh", dsh_runner.DshRunnerRuntime(None, dsh=tmp_path / "dsh"))
        previous = set_capability(SdkCapability(composition_ready=False))
        assert dsh_sdk_launch.sdk_entry_enabled() is False
        owned = SessionManager(tmp_path / "runtime", ceiling=1)
        try:
            owned.bind_worker_adapter()
            assert dsh_sdk_launch.sdk_entry_enabled() is True
        finally:
            owned.close()
            set_capability(previous)
        assert dsh_sdk_launch.sdk_entry_enabled() is False
        # the plain sdk transport (no Worker adapter) never opens it
        plain = SessionManager(tmp_path / "runtime2", ceiling=1)
        try:
            plain.bind_adapter()
            assert dsh_sdk_launch.sdk_entry_enabled() is False
        finally:
            plain.close()

    def test_a_worker_with_plugins_is_not_stopped_at_launch_once_the_entry_is_open(self, tmp_path, monkeypatch, switch):
        monkeypatch.setattr(dsh_sdk_launch, "sdk_entry_enabled", lambda: True)
        profile = type("P", (), {"name": "p", "engine_options": EngineOptions.parse({"dsh_plugins": [
            {"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": "a" * 64, "config": {}}]}),
            "runtime": type("R", (), {"type": "dsh", "name": "dsh"})()})()
        assert asyncio.run(dsh_sdk_launch.launch_problem(profile, "worker", room_on=False)) is None
        monkeypatch.setattr(dsh_sdk_launch, "sdk_entry_enabled", lambda: False)
        assert "not enabled" in asyncio.run(dsh_sdk_launch.launch_problem(profile, "worker", room_on=False))

    def test_a_worker_without_plugins_never_reaches_the_plan(self, setup, monkeypatch):
        """Default off: the composition, command and record of a plain Worker are the ones it had."""
        def planned(*args, **kwargs):
            raise AssertionError("a Worker without plugins must not be planned")

        monkeypatch.setattr(dsh_sdk_launch, "plan_launch", planned)
        s = setup()

        async def main():
            handle = s.run()
            events = await collect(handle)
            await handle.wait()
            return handle, events

        handle, events = asyncio.run(main())
        assert s.profiles == ["sdk"] and handle.launch_record == {}
        assert handle.command[:3] == ["dsh", "--profile", "sdk"]
        assert result_of(events)["is_error"] is False
        assert isinstance(s.runtime, sdk_worker.SdkWorkerRuntime)

    def test_an_agent_room_run_with_plugins_is_refused_before_a_plan(self, setup, tmp_path, switch):
        s = setup()
        launch = with_plugins(s, {"id": "ro", "name": "@synthetic/ro", "version": "0.0.1",
                                  "fingerprint": "a" * 64, "config": {}})
        with pytest.raises(RuntimeUnsupported, match="sdk_worker_refused: agent_room"):
            s.run(launch, tools=object())
        no_process_started(s)


class ReplacedProfile(FakeEngine):
    """An engine whose profile creation fails or changes the store after the patch was written."""

    def __init__(self, action) -> None:
        super().__init__()
        self.action = action

    def init_profile(self, dsh_home, profile):
        self.action()
        return super().init_profile(dsh_home, profile)


@pytest.mark.usefixtures("pnpm_stub", "switch")
class TestPluginLaunchGuards:
    def _guard(self, handle):
        return next(item for row in handle._composition.patch for item in row.get("insert", [])
                    if item["id"] == "looper-dsh-guard")

    @pytest.mark.parametrize("limit", [1, 7, 50])
    def test_the_plugin_path_carries_the_same_request_cap_as_the_plain_path(self, setup, tmp_path, limit):
        """Mutation: composing the plugin path with ``max_requests=None`` leaves the guard without a cap."""
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        launch = with_plugins(s, ref(registered(s, tmp_path)))
        handle = s.run(launch, max_turns=limit)
        asyncio.run(handle.launch())
        try:
            assert self._guard(handle)["config"]["maxRequests"] == limit
            plain = s.run(max_turns=limit)
            assert self._guard(plain)["config"]["maxRequests"] == limit
        finally:
            asyncio.run(handle.end())

    def test_a_refusal_after_the_patch_was_written_leaves_no_session_directory(self, setup, tmp_path):
        """The store changes while the profile is made, so the last verification refuses after the patch exists.
        Mutation: replacing the directory removal in the refusal branch with ``pass`` turns this red."""
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        version = registered(s, tmp_path)
        store = s.manager.runtime_root / "dsh-plugins" / "store" / version.fingerprint
        seen: list[bool] = []

        def tamper():
            seen.append(any(s.manager.session_dir.rglob("looper.json")))
            target = next(p for p in sorted(store.rglob("index.js")) if "node_modules" not in p.parts)
            _unseal(store)
            target.write_text(target.read_text() + " ")

        launch = with_plugins(s, ref(version))
        s.runtime.plugin_engine = lambda: ReplacedProfile(tamper)

        async def main():
            with pytest.raises(RuntimeUnsupported, match="plugin_launch_refused"):
                await s.run(launch).launch()

        asyncio.run(main())
        assert seen == [True]  # the patch was on disk when the refusal came
        no_process_started(s)

    def test_an_untyped_profile_failure_is_a_typed_refusal_and_cleans_up(self, setup, tmp_path):
        """Mutation: catching only ``PluginError``/``OSError`` lets the timeout escape untyped."""
        import subprocess

        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        launch = with_plugins(s, ref(registered(s, tmp_path)))

        def timeout():
            raise subprocess.TimeoutExpired(["dsh", str(s.manager.runtime_root)], 60)

        s.runtime.plugin_engine = lambda: ReplacedProfile(timeout)

        async def main():
            with pytest.raises(RuntimeUnsupported, match="sdk_worker_refused: plugin_launch_refused") as info:
                await s.run(launch).launch()
            return str(info.value)

        text = asyncio.run(main())
        assert str(s.manager.runtime_root) not in text
        no_process_started(s)

    def test_a_refusal_text_never_carries_the_runtime_roots_path(self, setup, tmp_path):
        s = setup("worker", "--tools", PLUGIN_TOOLS, "--call", "synthetic_ro")
        launch = with_plugins(s, ref(registered(s, tmp_path)))

        def missing():
            raise OSError(2, "No such file", str(s.manager.runtime_root / "dsh-plugins" / "x"))

        s.runtime.plugin_engine = lambda: ReplacedProfile(missing)

        async def main():
            with pytest.raises(RuntimeUnsupported, match="plugin_launch_refused") as info:
                await s.run(launch).launch()
            return str(info.value)

        text = asyncio.run(main())
        assert str(s.manager.runtime_root) not in text and str(tmp_path) not in text
        no_process_started(s)


# -- the plugin Worker's wiring to the admission gateway ---------------------------------------------------------------

PLUGIN_TOOL_LIST = PLUGIN_TOOLS.split(",")
FIXED_TOOL_LIST = PLUGIN_TOOL_LIST[:-1]


def _admit(handle, names):
    """The gateway's decision for a model request that carries ``names`` as its tools, with a turn open."""
    grant = handle._grant
    grant.turn_open = lambda: True  # the turn-open question has its own tests; this one is about the tool set
    body = json.dumps({"model": grant.model, "messages": [], "tools": [{"name": n} for n in names]}).encode()
    _, reason, _ = handle._manager.gateway.admit(handle._session_id, [("x-api-key", grant.token)], "POST",
                                                 "/v1/messages", body)
    return reason


@pytest.mark.usefixtures("pnpm_stub", "switch")
class TestPluginWorkerGateway:
    def test_the_grant_carries_the_launchs_declared_tools_and_a_plugin_worker_is_admitted(self, setup, tmp_path):
        """Mutation: registering the grant with the fixed Worker tools only (no plugin tools) turns this red, and
        so does widening it to every tool."""
        s = setup("worker", "--tools", PLUGIN_TOOLS)
        launch = with_plugins(s, ref(registered(s, tmp_path)))
        handle = s.run(launch)
        asyncio.run(handle.launch())
        try:
            assert handle._grant.tools == frozenset(PLUGIN_TOOL_LIST) == frozenset(handle._composition.tools)
            assert _admit(handle, PLUGIN_TOOL_LIST) is None  # the plugin Worker's real tool list passes
            assert _admit(handle, ["synthetic_ro"]) is None
            assert _admit(handle, [*PLUGIN_TOOL_LIST, "undeclared_tool"]) == "tool"
            assert _admit(handle, ["undeclared_tool"]) == "tool"
        finally:
            asyncio.run(handle.end())

    def test_a_plugin_of_another_launch_is_not_in_this_launchs_grant(self, setup, tmp_path):
        """A launch whose profile loads no plugin tool gets no plugin name in its grant."""
        s = setup("worker", "--tools", PLUGIN_TOOLS)
        handle = s.run()
        asyncio.run(handle.launch())
        try:
            assert _admit(handle, FIXED_TOOL_LIST) is None
            assert _admit(handle, ["synthetic_ro"]) == "tool"
        finally:
            asyncio.run(handle.end())

    def test_a_non_plugin_workers_grant_is_the_fixed_worker_tool_set(self, setup):
        from looper.agents.runtimes.dsh_sdk_composition import MODEL_VISIBLE_TOOLS

        s = setup("worker")
        handle = s.run()
        try:
            assert handle._grant.tools == frozenset(MODEL_VISIBLE_TOOLS["worker"])
            assert handle._composition.tools == MODEL_VISIBLE_TOOLS["worker"]
        finally:
            asyncio.run(handle.end())

    def test_the_plugin_launch_has_no_key_in_its_environment_and_uses_the_grants_base_url_and_token_pipe(
            self, setup, tmp_path):
        """Mutations: handing the plugin path the provider endpoint and the key in its environment with no gateway
        and no token pipe turns every assertion here red."""
        from looper.agents.runtimes.dsh_sdk_composition import GATEWAY_FD_ENV, KEY_ENV

        s = setup("worker", "--tools", PLUGIN_TOOLS)
        report = s.tmp / "plugin-gateway-report.json"
        s.argv.extend(["--report", str(report)])
        launch = with_plugins(s, ref(registered(s, tmp_path)))
        handle = s.run(launch)
        asyncio.run(handle.launch())
        try:
            seen = json.loads(report.read_text())
            grant = handle._grant
            provider_key = grant.api_key
            assert provider_key
            # no provider key and no key binding in the launched environment, none in the patch either
            assert KEY_ENV not in seen["env"] and seen["has_api_key"] is False
            assert provider_key not in json.dumps(seen["env"])
            assert provider_key not in json.dumps(handle._composition.patch)
            assert not [name for name, value in seen["env"].items() if value == provider_key]
            # the token comes over the pipe, and the provider's base URL in the patch is the grant's loopback gateway
            assert GATEWAY_FD_ENV in seen["env"]
            assert seen["gateway_token"] == grant.token
            assert grant.token not in json.dumps(seen["env"])
            assert handle._composition.gateway is True
            patch_text = json.dumps(handle._composition.patch)
            assert grant.base_url in patch_text
            assert grant.upstream not in patch_text
        finally:
            asyncio.run(handle.end())

    def test_a_refused_plan_revokes_the_grant(self, setup, tmp_path, switch):
        s = setup("worker", "--tools", PLUGIN_TOOLS)
        launch = with_plugins(s, ref(registered(s, tmp_path)))
        handle = s.run(launch)
        switch["on"] = False

        async def main():
            with pytest.raises(RuntimeUnsupported, match="switch_off"):
                await handle.launch()

        asyncio.run(main())
        assert handle._grant.revoked is True
