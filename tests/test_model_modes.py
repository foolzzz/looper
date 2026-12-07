from looper.agents import model_modes
from looper.agents.model_uses import REGISTRY
from looper.agents.profile_registry import builtin_profile


def test_claude_mode_matches_builtin_profiles():
    assert model_modes.CLAUDE == {
        use.id: None if use.no_default else builtin_profile(use.role.value).id
        for use in REGISTRY if use.follows is None
    }


def test_deepseek_mode_has_one_assignment_per_settable_use():
    assert model_modes.DEEPSEEK.keys() == model_modes.CLAUDE.keys()
    assert set(model_modes.DEEPSEEK.values()) == {"dsh/deepseek-v4-pro", "dsh/deepseek-flash"}
    assert model_modes.DEEPSEEK["worker"] == model_modes.DEEPSEEK["reviewer"]


def test_use_for_role_names_the_processor_subscription_use():
    from looper.agents.mode_selection import use_for_role

    assert use_for_role("processor") == "processor.subscription"
    assert use_for_role("worker") == "worker"
    assert use_for_role("explorer") == "explorer"


def test_operations_generate_operator_cli_commands_and_stay_out_of_tools():
    from looper import loopercli
    from looper.agents import api_v1
    from looper.agents.ops import client_policy

    commands = {
        name: op for group, name, _, _, op in loopercli.generated_operations(api_v1.document())
        if group == "model-modes"
    }
    writes = {"create", "update", "copy", "delete", "switch", "save-current"}
    assert commands.keys() == writes | {"list", "get"}
    for op in api_v1.operations():
        if op.operation_id.startswith("model_modes."):
            name = op.operation_id.split(".")[1].replace("_", "-")
            assert commands[name].operator_only == (name in writes)
            assert op.tool is None
            if name in writes:
                assert op.operation_id in client_policy.POLICY


def test_deepseek_requires_catalog_prices():
    from types import SimpleNamespace as Value

    from looper.agents.runtimes.pricing import BUILTIN_PRICES, PRICE_FIELDS

    for profile_name, (name, background) in model_modes._DEEPSEEK_MODELS.items():
        prices = BUILTIN_PRICES[name.removesuffix("[1m]")]
        model = Value(name=name, background_model=background, protocol=Value(value="anthropic-messages"),
                      **{field: getattr(prices, field) for field in PRICE_FIELDS})
        resolved = Value(model=model, endpoint=Value(base_url="https://api.deepseek.com/anthropic"))
        profile = Value(runtime=Value(type="dsh"), effort="high", agent_teams=False, resolved_model=resolved)
        assert model_modes._deepseek_reasons(profile, profile_name) == []
        model.cache_write_usd_per_mtok = None
        assert model_modes._deepseek_reasons(profile, profile_name) == ["prices_incomplete"]
