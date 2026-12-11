"""The launch plan of a Worker that loads Agent Profile plugins (looper/agents/runtimes/dsh_sdk_launch.py).

It is a security boundary: a plugin runs in the agent's process with the operator's authority, so the plan verifies every
plugin against the store before anything is composed, extends the guard's allowlist by exactly the tools recorded at
registration, and records what ran. The engine and the package manager are stand-ins (the installed ``dsh`` is
exercised in test_dsh_sdk_launch_installed.py). Each test that guards a check names the mutation that turns it red.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents import dsh_plugins as plugins
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.engine_options import EngineOptions
from looper.agents.profile_registry import LegacyProviderSpec as ProviderSpec, RuntimeSpec
from looper.agents.runtimes import ApiProtocol, AuthKind, dsh_sdk_composition as sdk, dsh_sdk_launch as launch
from tests.runtime_model_helpers import resolved_profile
from tests.test_dsh_plugins import FIXTURES, FakeEngine, Recorder, fresh_baseline, pnpm_on_path  # noqa: F401
from tests.test_dsh_plugins import _unseal
from tests.launch_test_support import launch_use_id

PROVIDER = ProviderSpec("gateway", "Messages gateway", AuthKind.API_KEY, frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
                        base_url="https://gateway.example/anthropic/v1/", api_key="test-dsh-key")
DSH = RuntimeSpec("rt-dsh", "dsh", "dsh")


@pytest.fixture
def runtime_root(tmp_path) -> Path:
    root = tmp_path / "runtime"
    root.mkdir()
    return root


def register(tmp_path, runtime_root, fixture="ro", *, engine=None) -> plugins.Version:
    source = tmp_path / "src" / fixture
    shutil.copytree(FIXTURES / fixture, source)
    engine = engine or FakeEngine()
    staged = plugins.stage(source, runtime_root=runtime_root, work_dirs=[], engine=engine, runner=Recorder())
    version = plugins.commit(staged, runtime_root=runtime_root, engine=engine)
    plugins.Registry(runtime_root).add(staged.manifest.name, version)
    return version


def ref(version: plugins.Version, *, name="@synthetic/ro", ident="ro", config=None, shown_version=None) -> dict:
    return {"id": ident, "name": name, "version": shown_version or version.version, "fingerprint": version.fingerprint,
            "config": {"limit": 3} if config is None else config}


def profile_with(*entries, runtime=DSH, name="plugin-profile"):
    return SimpleNamespace(name=name, runtime=runtime, engine_options=EngineOptions.parse({"dsh_plugins": list(entries)}))


def arguments(tmp_path, **changes):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return {**dict(root=tmp_path / "process", route="deepseek-official", model="deepseek-flash",
                   base_url="http://127.0.0.1:9", workspace=workspace, inherited={"PATH": "/usr/bin", "LANG": "C"},
                   binding={"DEEPSEEK_API_KEY": "synthetic-key"}), **changes}


def plan(tmp_path, runtime_root, profile, *, role="worker", switch_on=True, room_on=False, engine=None, **changes):
    return launch.plan_launch(profile=profile, role=role, runtime_root=runtime_root, switch_on=switch_on,
                              room_on=room_on, engine=engine or FakeEngine(), **arguments(tmp_path, **changes))


def refused(code, tmp_path, runtime_root, profile, **kwargs):
    with pytest.raises(launch.PluginLaunchRefused) as caught:
        plan(tmp_path, runtime_root, profile, **kwargs)
    assert caught.value.code == code, (caught.value.code, str(caught.value))
    # A refusal comes before anything is created for the launch.
    assert not (tmp_path / "process").exists()
    return caught.value


def inserts(patch):
    return [item for row in patch for item in row.get("insert", [])]


@pytest.mark.usefixtures("pnpm_on_path")
class TestThePlan:
    def test_one_plugin_is_patched_allowlisted_placed_and_recorded(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        assert version.tools == ("synthetic_ro",)
        result = plan(tmp_path, runtime_root, profile_with(ref(version)))
        composition = result.composition
        # the patch: Looper's own entries first, then the plugin's {id, name, config}
        assert [item["id"] for item in inserts(composition.patch)] == ["looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts", "ro"]
        assert inserts(composition.patch)[-1] == {"id": "ro", "name": "@synthetic/ro", "config": {"limit": 3}}
        # the guard allows the role's tools plus exactly the plugin's recorded tool
        guard = inserts(composition.patch)[0]["config"]
        assert guard["allow"] == [*sdk.WORKER_TOOLS, "synthetic_ro"]
        assert composition.tools == (*sdk.WORKER_TOOLS, "synthetic_ro")
        # the launch runs in its own fresh profile, not the shipped sdk one
        assert composition.argv("dsh")[:3] == ["dsh", "--profile", plugins.PROFILE]
        written = composition.patch_file.read_text()
        assert json.loads(written) == composition.patch
        assert composition.patch_sha256 == hashlib.sha256(written.encode()).hexdigest()
        # the plugin tree is referenced from the store, read-only, in the fresh per-launch home
        home = composition.layout.root / "dsh" / "profiles" / plugins.PROFILE
        link = home / "node_modules" / "dep"
        assert link.is_symlink()
        store = runtime_root / "dsh-plugins" / "store" / version.fingerprint
        assert link.resolve().is_relative_to(store.resolve())
        assert not os.access(store / "plugin" / "index.js", os.W_OK)
        # the manifest
        [recorded] = result.manifest["dsh_plugins"]
        assert recorded["name"] == "@synthetic/ro" and recorded["version"] == "0.0.1"
        assert recorded["fingerprint"] == version.fingerprint
        assert recorded["config_sha256"] == hashlib.sha256(
            json.dumps({"limit": 3}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert recorded["launch_fingerprint"] == plugins.launch_fingerprint(version.fingerprint, {"limit": 3})
        assert recorded["tools"] == ["synthetic_ro"]
        assert result.manifest["patch_sha256"] == composition.patch_sha256
        assert result.manifest["tools"] == [*sdk.WORKER_TOOLS, "synthetic_ro"]
        assert "limit" not in json.dumps(result.manifest)  # the configuration itself is never in the manifest

    def test_the_config_changes_the_launch_identity(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        first = plan(tmp_path, runtime_root, profile_with(ref(version, config={"limit": 3})))
        second = plan(tmp_path, runtime_root, profile_with(ref(version, config={"limit": 4})),
                      root=tmp_path / "process2")
        a, b = first.manifest["dsh_plugins"][0], second.manifest["dsh_plugins"][0]
        assert a["config_sha256"] != b["config_sha256"] and a["launch_fingerprint"] != b["launch_fingerprint"]
        assert first.manifest["patch_sha256"] != second.manifest["patch_sha256"]

    def test_the_allowlist_is_extended_by_exactly_the_recorded_tools(self, tmp_path, runtime_root):
        """Mutations: not extending the allowlist drops the plugin tool; extending it by an unrecorded name adds one."""
        version = register(tmp_path, runtime_root, "side")
        assert version.tools == ("synthetic_write",)
        result = plan(tmp_path, runtime_root, profile_with(ref(version, name="@synthetic/side", ident="side")))
        guard = inserts(result.composition.patch)[0]["config"]["allow"]
        assert guard == [*sdk.WORKER_TOOLS, "synthetic_write"]
        assert set(guard) - set(sdk.WORKER_TOOLS) == set(version.tools)

    def test_the_patch_refuses_a_tool_name_a_built_in_tool_has_and_a_tool_without_a_plugin(self, tmp_path):
        base = dict(role="worker", route="r", model="m", base_url="http://127.0.0.1:9", workspace=tmp_path)
        entry = {"id": "p", "name": "@s/p", "config": {}}
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugins=[entry], plugin_tools=["bash"])
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugin_tools=["synthetic_ro"])
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugins=[entry], plugin_tools=["x", "x"])
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugins=[entry], plugin_tools=["x"], read_only=True)
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugins=[{**entry, "id": "looper-dsh-guard"}])
        with pytest.raises(sdk.CompositionRefused):
            sdk.sdk_patch(**base, plugins=[{**entry, "id": "tool-web"}])  # an id the composition disables

    def test_without_plugins_the_composition_is_unchanged(self, tmp_path):
        base = dict(role="worker", route="r", model="m", base_url="http://127.0.0.1:9", workspace=tmp_path)
        assert sdk.sdk_patch(**base) == sdk.sdk_patch(**base, plugins=(), plugin_tools=())
        assert [item["id"] for item in inserts(sdk.sdk_patch(**base))] == ["looper-dsh-guard", "looper-dsh-bash", "looper-dsh-timeouts"]
        assert inserts(sdk.sdk_patch(**base))[0]["config"]["allow"] == list(sdk.WORKER_TOOLS)

    # --- verification: any failure refuses the launch, and nothing is created ----------------------------------------

    def test_one_changed_byte_in_the_store_refuses_the_launch(self, tmp_path, runtime_root):
        """Mutation: skipping ``verify_registered`` lets this launch through."""
        version = register(tmp_path, runtime_root)
        stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
        _unseal(stored)
        index = stored / "plugin" / "index.js"
        index.write_bytes(index.read_bytes() + b" ")
        error = refused("fingerprint_mismatch", tmp_path, runtime_root, profile_with(ref(version)))
        assert "@synthetic/ro" in str(error)

    def test_an_added_file_in_the_store_refuses_the_launch(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint
        _unseal(stored)
        (stored / "plugin" / "extra.js").write_text("export {}")
        refused("fingerprint_mismatch", tmp_path, runtime_root, profile_with(ref(version)))

    def test_a_plugin_changed_after_the_first_check_is_caught_by_the_last(self, tmp_path, runtime_root, monkeypatch):
        version = register(tmp_path, runtime_root)
        stored = runtime_root / "dsh-plugins" / "store" / version.fingerprint

        class Tampering(FakeEngine):
            def init_profile(self, dsh_home, profile):
                directory = super().init_profile(dsh_home, profile)
                _unseal(stored)
                (stored / "plugin" / "index.js").write_text("export const name = 'x'")
                return directory

        with pytest.raises(launch.PluginLaunchRefused) as caught:
            plan(tmp_path, runtime_root, profile_with(ref(version)), engine=Tampering())
        assert caught.value.code == "fingerprint_mismatch"

    def test_a_plugin_that_is_not_registered_or_whose_store_is_gone_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        refused("not_found", tmp_path, runtime_root, profile_with(ref(version, name="@synthetic/other")))
        other = {**ref(version), "fingerprint": "f" * 64}
        refused("not_found", tmp_path, runtime_root, profile_with(other))
        _unseal(runtime_root / "dsh-plugins" / "store" / version.fingerprint)
        shutil.rmtree(runtime_root / "dsh-plugins" / "store" / version.fingerprint)
        refused("fingerprint_mismatch", tmp_path, runtime_root, profile_with(ref(version)))

    def test_a_version_the_profile_names_wrongly_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        refused("version_mismatch", tmp_path, runtime_root, profile_with(ref(version, shown_version="9.9.9")))

    def test_a_plugin_with_no_selected_version_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        registry = runtime_root / "dsh-plugins" / "registry.json"
        data = json.loads(registry.read_text())
        data["plugins"]["@synthetic/ro"]["selected"] = None
        registry.write_text(json.dumps(data))
        refused("unselected", tmp_path, runtime_root, profile_with(ref(version)))

    def test_a_version_for_another_dsh_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        registry = runtime_root / "dsh-plugins" / "registry.json"
        data = json.loads(registry.read_text())
        data["plugins"]["@synthetic/ro"]["versions"][0]["engines_dsh"] = "9.0.0"
        registry.write_text(json.dumps(data))
        refused("engine_mismatch", tmp_path, runtime_root, profile_with(ref(version)))

    def test_an_older_pinned_version_still_launches_after_a_newer_one_is_selected(self, tmp_path, runtime_root):
        """Rollback and upgrade are the operator's explicit pin: selecting another version does not stop a profile
        that names an older registered one."""
        first = register(tmp_path, runtime_root)
        shutil.rmtree(tmp_path / "src" / "ro")
        shutil.copytree(FIXTURES / "ro", tmp_path / "src" / "ro")
        (tmp_path / "src" / "ro" / "index.js").write_text((FIXTURES / "ro" / "index.js").read_text() + "\n// v2\n")
        engine = FakeEngine()
        staged = plugins.stage(tmp_path / "src" / "ro", runtime_root=runtime_root, work_dirs=[], engine=engine,
                               runner=Recorder())
        second = plugins.commit(staged, runtime_root=runtime_root, engine=engine)
        plugins.Registry(runtime_root).add("@synthetic/ro", second)
        assert plugins.Registry(runtime_root).get("@synthetic/ro")["selected"] == second.fingerprint
        assert plan(tmp_path, runtime_root, profile_with(ref(first))).manifest["dsh_plugins"][0][
            "fingerprint"] == first.fingerprint

    # --- who may launch -----------------------------------------------------------------------------------------------

    @pytest.mark.parametrize("role", ["planner", "reviewer", "manager", "explorer"])
    def test_only_a_worker_launches_plugins(self, tmp_path, runtime_root, role):
        version = register(tmp_path, runtime_root)
        refused("role", tmp_path, runtime_root, profile_with(ref(version)), role=role)

    def test_a_task_with_the_room_on_does_not_take_the_path(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        refused("room", tmp_path, runtime_root, profile_with(ref(version)), room_on=True)

    def test_the_experimental_switch_off_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        refused("switch_off", tmp_path, runtime_root, profile_with(ref(version)), switch_on=False)

    def test_another_runtime_refuses(self, tmp_path, runtime_root):
        version = register(tmp_path, runtime_root)
        refused("unsupported_runtime", tmp_path, runtime_root,
                profile_with(ref(version), runtime=RuntimeSpec("rt", "claude", "claude-code")))

    def test_an_unreadable_stored_option_refuses(self, tmp_path, runtime_root):
        profile = SimpleNamespace(name="p", runtime=DSH, engine_options=EngineOptions.stored({"dsh_plugins": [1]}))
        refused("unreadable", tmp_path, runtime_root, profile)

    def test_a_profile_without_plugins_has_no_plan(self, tmp_path, runtime_root):
        refused("no_plugins", tmp_path, runtime_root, profile_with())

    def test_two_plugins_that_need_the_same_package_are_refused_not_merged(self, tmp_path, runtime_root):
        one, two = register(tmp_path, runtime_root), register(tmp_path, runtime_root, "side")
        profile = profile_with(ref(one), ref(two, name="@synthetic/side", ident="side"))
        refused("dependency_conflict", tmp_path, runtime_root, profile)


# --- the launch-time checks (fail closed) --------------------------------------------------------------------------


@pytest.fixture
def on(monkeypatch):
    """The switch on and the sdk entry taken."""
    from looper.agents import dsh_plugin_switch

    async def enabled():
        return True

    monkeypatch.setattr(dsh_plugin_switch, "enabled", enabled)
    monkeypatch.setattr(launch, "sdk_entry_enabled", lambda: True)


def problem(profile, role="worker", room_on=False):
    return asyncio.run(launch.launch_problem(profile, role, room_on=room_on))


def test_a_launch_with_no_plugins_has_no_problem_whatever_is_off():
    assert problem(profile_with(), "planner", True) is None


def test_every_condition_is_checked_again_at_launch(on, monkeypatch, tmp_path, runtime_root):
    profile = profile_with({"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": "a" * 64})
    assert problem(profile) is None
    for role in ("planner", "reviewer", "manager"):
        assert "only a Worker" in problem(profile, role)
    assert problem(profile, "explorer") is None  # its launch drops the plugins instead
    assert "agent room" in problem(profile, room_on=True)
    claude = SimpleNamespace(name="p", runtime=RuntimeSpec("rt", "claude", "claude-code"),
                             engine_options=profile.engine_options)
    assert "supported only by the DSH runtime" in problem(claude)
    damaged = SimpleNamespace(name="p", runtime=DSH, engine_options=EngineOptions.stored("not json"))
    assert "stored engine options" in problem(damaged)
    monkeypatch.setattr(launch, "sdk_entry_enabled", lambda: False)
    assert "sdk entry" in problem(profile)

    async def off():
        return False

    from looper.agents import dsh_plugin_switch

    monkeypatch.setattr(dsh_plugin_switch, "enabled", off)
    monkeypatch.setattr(launch, "sdk_entry_enabled", lambda: True)
    assert "off" in problem(profile)


def test_no_launch_takes_the_sdk_entry_until_the_entry_exists():
    assert launch.sdk_entry_enabled() is False


# --- the explorer and a consult run without the plugins -------------------------------------------------------------


def _settings(*entries):
    runtime = RuntimeSpec("rt-dsh", "dsh", "dsh")
    return AgentSettings(profile=resolved_profile(
        "p", "plugin-profile", runtime, PROVIDER, "deepseek-flash",
        engine_options=EngineOptions.parse({"dsh_plugins": list(entries)})))


ENTRY = {"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": "a" * 64}


@pytest.mark.parametrize("kwargs", [dict(role=AgentType.EXPLORER, access=Access.EXPLORE),
                                    dict(role=AgentType.EXPLORER),
                                    dict(role=AgentType.WORKER, access=Access.CONSULT)])
def test_an_explorer_and_a_consult_get_the_profile_without_plugins_and_an_audit_line(kwargs, caplog):
    settings = _settings(ENTRY)
    with caplog.at_level("INFO"):
        started = Launch(settings, **kwargs, use_id=launch_use_id(kwargs.get("role")))
    assert not started.settings.profile.engine_options.dsh_plugins
    assert started.plugins_dropped and "plugin-profile" in started.plugins_dropped
    assert "@synthetic/ro@0.0.1" in started.plugins_dropped
    assert started.plugins_dropped in caplog.text
    assert settings.profile.engine_options.dsh_plugins, "the stored profile is not changed"


def test_the_dropped_plugins_audit_line_is_in_the_run_record_not_only_the_log():
    """The record is what the run recorder stores durably; a launch that dropped nothing adds no key.
    Mutation: leave ``plugins_dropped`` out of ``Launch.record`` and this turns red."""
    dropped = Launch(_settings(ENTRY), role=AgentType.EXPLORER, access=Access.EXPLORE, use_id="explorer").record()
    assert "@synthetic/ro@0.0.1" in dropped["plugins_dropped"] and "plugin-profile" in dropped["plugins_dropped"]
    assert "plugins_dropped" not in Launch(_settings(ENTRY), role=AgentType.WORKER, use_id="worker").record()
    assert "plugins_dropped" not in Launch(_settings(), role=AgentType.EXPLORER, access=Access.EXPLORE, use_id="explorer").record()


@pytest.mark.parametrize("kwargs", [dict(role=AgentType.WORKER), dict(role=AgentType.REVIEWER), dict(role=AgentType.TASK_MANAGER)])
def test_any_other_launch_keeps_the_profile_as_it_is(kwargs):
    settings = _settings(ENTRY)
    started = Launch(settings, **kwargs, use_id=launch_use_id(kwargs.get("role")))
    assert started.settings is settings and started.plugins_dropped is None


def test_a_profile_without_plugins_is_launched_untouched():
    settings = _settings()
    started = Launch(settings, role=AgentType.EXPLORER, access=Access.EXPLORE, use_id="explorer")
    assert started.plugins_dropped is None
