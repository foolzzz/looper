"""An Agent Profile's engine options (DSH plugins): typed parsing, reads of old rows, the two role/room refusals,
masking on export, and the audit line of a launch that drops the plugins. No database."""

from __future__ import annotations

import json

import pytest

from looper.agents import engine_options as eo
from looper.agents.engine_options import EngineOptions, PluginRefusal
from looper.agents.runtimes import dsh_sdk_composition as sdk

FINGERPRINT = "a" * 64


def entry(**changes):
    return {**{"id": "ro", "name": "@synthetic/ro", "version": "0.0.1", "fingerprint": FINGERPRINT,
               "config": {"limit": 3}}, **changes}


def options(*entries) -> EngineOptions:
    return EngineOptions.parse({"dsh_plugins": list(entries or [entry()])})


def test_a_plugin_entry_is_a_typed_record_and_round_trips():
    parsed = options()
    [ref] = parsed.dsh_plugins
    assert (ref.id, ref.name, ref.version, ref.fingerprint, dict(ref.config)) == (
        "ro", "@synthetic/ro", "0.0.1", FINGERPRINT, {"limit": 3})
    assert EngineOptions.parse(parsed.to_dict()) == parsed


@pytest.mark.parametrize("raw", [None, {}, {"dsh_plugins": []}])
def test_no_options_is_stored_as_an_empty_object(raw):
    parsed = EngineOptions.parse(raw)
    assert not parsed and parsed.to_dict() == {} and parsed.export() == {}


@pytest.mark.parametrize("raw", [
    "x", [], {"other": 1}, {"dsh_plugins": "x"}, {"dsh_plugins": [1]}, {"dsh_plugins": [entry(extra=1)]},
    {"dsh_plugins": [entry(id="")]}, {"dsh_plugins": [entry(id="UP")]}, {"dsh_plugins": [entry(name="bad name")]},
    {"dsh_plugins": [entry(version="")]}, {"dsh_plugins": [entry(fingerprint="short")]},
    {"dsh_plugins": [entry(config=[])]}, {"dsh_plugins": [entry(config={"x": float("nan")})]},
    {"dsh_plugins": [entry(config={"x": "y" * eo.CONFIG_MAX_BYTES})]},
    {"dsh_plugins": [entry(), entry(name="@synthetic/two")]},  # a repeated id
    {"dsh_plugins": [entry(), entry(id="two")]},  # a repeated name
    {"dsh_plugins": [entry(id=f"p{n}", name=f"@s/p{n}") for n in range(eo.MAX_PLUGINS + 1)]},
])
def test_invalid_options_are_a_typed_refusal(raw):
    with pytest.raises(PluginRefusal) as caught:
        EngineOptions.parse(raw)
    assert caught.value.code in ("invalid", "reserved")


@pytest.mark.parametrize("changes", [{"name": "@deepseek-ai/dsh-base"}, {"name": "@looper/guard"},
                                     {"id": "llm-deepseek"}, {"id": "looper-dsh-guard"}])
def test_looper_and_built_in_names_and_ids_are_refused(changes):
    with pytest.raises(PluginRefusal) as caught:
        options(entry(**changes))
    assert caught.value.code == "reserved"


def test_the_reserved_ids_are_the_ids_the_sdk_patch_uses():
    assert eo.RESERVED_IDS == sdk.RESERVED_IDS | {"looper-registered-plugin"}


def test_rows_that_never_had_the_field_read_as_none_and_a_damaged_one_is_unreadable_not_an_error():
    assert EngineOptions.stored(None) == EngineOptions() and EngineOptions.stored({}) == EngineOptions()
    assert EngineOptions.stored("{}") == EngineOptions()
    stored = EngineOptions.stored(json.dumps(options().to_dict()))
    assert stored == options() and stored.dsh_plugins
    for damaged in ("not json", {"dsh_plugins": [{"id": 1}]}, [1]):
        read = EngineOptions.stored(damaged)
        assert read.dsh_plugins == () and read.unreadable and bool(read)


def test_a_read_shows_names_versions_and_short_fingerprints_never_the_config():
    view = options(entry(config={"token": "secret-value"})).view()
    [shown] = view["dsh_plugins"]
    assert shown["fingerprint"] == FINGERPRINT[:12] and shown["name"] == "@synthetic/ro" and shown["version"] == "0.0.1"
    assert "secret-value" not in json.dumps(view) and "config" not in shown


def test_an_export_masks_secrets_and_paths_and_carries_the_config_hash():
    parsed = options(entry(config={"apiToken": "secret-value", "dataDir": "/private/place", "limit": 3}))
    [exported] = parsed.export()["dsh_plugins"]
    text = json.dumps(exported)
    assert "secret-value" not in text and "/private/place" not in text
    assert exported["config"]["limit"] == 3 and exported["config"]["apiToken"] == "***"
    assert exported["config_sha256"] == parsed.dsh_plugins[0].config_sha256
    assert len(exported["config_sha256"]) == 64


def test_the_config_is_part_of_the_launch_identity():
    assert options(entry(config={"limit": 3})).dsh_plugins[0].config_sha256 != options(
        entry(config={"limit": 4})).dsh_plugins[0].config_sha256


def test_the_config_hash_does_not_depend_on_a_secret():
    """The shown, exported and recorded hash is over the masked config: a guessed secret cannot be checked against it.
    Mutation: hash the unmasked config (``PluginRef.config_sha256``) and the first assertion turns red."""
    import hashlib

    real = {"apiToken": "hunter2", "limit": 3}
    ref = options(entry(config=real)).dsh_plugins[0]
    guess = hashlib.sha256(json.dumps(real, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert ref.config_sha256 != guess
    assert ref.config_sha256 == options(entry(config={"apiToken": "another", "limit": 3})).dsh_plugins[0].config_sha256
    assert ref.config_sha256 != options(entry(config={"apiToken": "hunter2", "limit": 4})).dsh_plugins[0].config_sha256
    from looper.agents import dsh_plugins

    tree = "a" * 64
    assert dsh_plugins.launch_fingerprint(tree, real) == dsh_plugins.launch_fingerprint(
        tree, {"apiToken": "another", "limit": 3})


# --- where plugins may be saved and run ---------------------------------------------------------------------------


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "omp", "grok", "pi", "acp", "api", "no-such-runtime"])
def test_only_the_dsh_runtime_takes_plugins(runtime):
    with pytest.raises(PluginRefusal) as caught:
        eo.check_runtime(options(), runtime)
    assert caught.value.code == "unsupported_runtime"
    eo.check_runtime(EngineOptions(), runtime)  # no plugins: any runtime


def test_the_dsh_runtime_declares_the_support_and_no_other_does():
    from looper.agents import runtimes

    assert {name for name, adapter in runtimes.ADAPTERS.items() if adapter.supports_plugins} == {"dsh"}
    eo.check_runtime(options(), "dsh")


@pytest.mark.parametrize("role", ["planner", "reviewer", "manager", "task_manager", "processor", "advisor",
                                  "advice_check", "leads_check"])
def test_a_profile_with_plugins_is_refused_for_every_role_but_the_worker(role):
    with pytest.raises(PluginRefusal) as caught:
        eo.check_role(options(), "p", role)
    assert caught.value.code == "role" and role in str(caught.value)


@pytest.mark.parametrize("role", ["worker", "explorer"])
def test_the_worker_and_the_explorer_are_not_refused(role):
    eo.check_role(options(), "p", role)


def test_a_profile_without_plugins_is_never_refused():
    for role in ("planner", "reviewer", "manager", "worker"):
        eo.check_role(EngineOptions(), "p", role)
    eo.check_room(EngineOptions(), "p", True)


def test_the_agent_room_and_plugins_cannot_meet():
    with pytest.raises(PluginRefusal) as caught:
        eo.check_room(options(), "p", True)
    assert caught.value.code == "room"
    eo.check_room(options(), "p", False)


def test_a_launch_that_drops_the_plugins_leaves_a_named_audit_line():
    line = eo.audit_line("my-profile", "explorer", options())
    assert "my-profile" in line and "@synthetic/ro@0.0.1" in line and "explorer" in line
    assert not eo.strip(options()).dsh_plugins and eo.strip(options()).to_dict() == {}
