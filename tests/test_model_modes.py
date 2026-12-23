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
    assert set(model_modes.DEEPSEEK.values()) == {"dsh/deepseek-flash"}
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


def test_deepseek_requires_effective_prices_and_accepts_flash_variants(monkeypatch):
    from looper.agents.profile_registry import Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType
    from looper.agents.runtimes.dsh import DshRuntime
    from looper.agents.runtimes import pricing

    runtime = RuntimeSpec("rt-dsh", "dsh", "dsh", "", DshRuntime().capabilities)
    provider = ProviderSpec("prov-ds", "DeepSeek", VendorType.DEEPSEEK, AuthKind.API_KEY)
    endpoint = Endpoint(provider.id, ApiProtocol.ANTHROPIC_MESSAGES, "https://api.deepseek.com/anthropic")

    def make_profile(model_name: str, background: str | None = "deepseek-flash", **price_overrides):
        model = ModelSpec("model-ds", provider.id, model_name, ApiProtocol.ANTHROPIC_MESSAGES,
                          background_model=background, **price_overrides)
        return ResolvedAgentProfile("agent-ds", "dsh/deepseek-flash", runtime, model.id, effort="high",
                                    resolved_model=ResolvedModel(model, provider, endpoint))

    for model_name in (
        "deepseek-flash[1m]",
        "deepseek-flash",
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash[1m]",
        "deepseek-v4-flash",
        "deepseek-v4-flash[1m]",
    ):
        for background in (
            None,
            "deepseek-flash",
            "deepseek-flash[1m]",
            "deepseek-v4.1-flash",
            "deepseek-v4.1-flash[1m]",
            "deepseek-v4-flash",
            "deepseek-v4-flash[1m]",
        ):
            # Built-in pricing covers deepseek-flash variants even with all raw DB price overrides NULL.
            assert model_modes._deepseek_reasons(make_profile(model_name, background), "dsh/deepseek-flash") == []

    assert "binding_invalid" in model_modes._deepseek_reasons(make_profile("deepseek-v4-pro[1m]"), "dsh/deepseek-flash")

    monkeypatch.setattr(pricing, "BUILTIN_PRICES", {})
    assert model_modes._deepseek_reasons(make_profile("deepseek-flash[1m]"), "dsh/deepseek-flash") == ["prices_incomplete"]


def test_deepseek_ark_mode_requires_openai_chat_non_official_endpoint_and_prices_dated_flash(monkeypatch):
    from looper.agents.profile_registry import Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType
    from looper.agents.runtimes.dsh import DshRuntime
    from looper.agents.runtimes import pricing

    assert "deepseek-ark" in model_modes.BUILTIN_MODE_KEYS
    assert model_modes.DEEPSEEK_ARK.keys() == model_modes.CLAUDE.keys()
    assert set(model_modes.DEEPSEEK_ARK.values()) == {"dsh/deepseek-ark"}
    assert model_modes.DEEPSEEK_ARK["worker"] == model_modes.DEEPSEEK_ARK["reviewer"]

    runtime = RuntimeSpec("rt-dsh", "dsh", "dsh", "", DshRuntime().capabilities)
    provider = ProviderSpec("prov-ark", "ark-agent-plan", VendorType.DEEPSEEK, AuthKind.API_KEY)
    ark_ep = Endpoint(provider.id, ApiProtocol.OPENAI_CHAT, "http://127.0.0.1:18322/v1")

    def make_profile(
        model_name: str,
        *,
        protocol: ApiProtocol = ApiProtocol.OPENAI_CHAT,
        base_url: str = "http://127.0.0.1:18322/v1",
        background: str | None = None,
    ):
        ep = Endpoint(provider.id, protocol, base_url)
        model = ModelSpec("model-ark", provider.id, model_name, protocol, background_model=background)
        return ResolvedAgentProfile("agent-ark", "dsh/deepseek-ark", runtime, model.id, effort="high",
                                    resolved_model=ResolvedModel(model, provider, ep))

    for model_name in ("deepseek-v4.1-flash-1214", "deepseek-v4.1-flash-1214[1m]", "deepseek-v4.1-flash", "deepseek-flash"):
        assert model_modes._deepseek_ark_reasons(make_profile(model_name), "dsh/deepseek-ark") == []

    # Official api.deepseek.com or anthropic-messages is rejected for deepseek-ark.
    assert "binding_invalid" in model_modes._deepseek_ark_reasons(
        make_profile("deepseek-v4.1-flash-1214", protocol=ApiProtocol.ANTHROPIC_MESSAGES), "dsh/deepseek-ark")
    assert "binding_invalid" in model_modes._deepseek_ark_reasons(
        make_profile("deepseek-flash", base_url="https://api.deepseek.com/v1"), "dsh/deepseek-ark")
    assert "binding_invalid" in model_modes._deepseek_ark_reasons(
        make_profile("deepseek-v4-pro"), "dsh/deepseek-ark")

    # Built-in pricing resolves date-stamped DeepSeek v4.1 Flash releases automatically.
    assert pricing.model_price(make_profile("deepseek-v4.1-flash-1214").resolved_model, "deepseek-v4.1-flash-1214").complete
    assert pricing.model_price(make_profile("deepseek-v4.1-flash-0115").resolved_model, "deepseek-v4.1-flash-0115").complete

    monkeypatch.setattr(pricing, "BUILTIN_PRICES", {})
    assert model_modes._deepseek_ark_reasons(make_profile("deepseek-v4.1-flash-1214"), "dsh/deepseek-ark") == ["prices_incomplete"]


def test_dsh_runner_allows_explorer_while_pi_runner_rejects_it(monkeypatch):
    from looper.agents.library import EMPTY_LIBRARY
    from looper.agents.model_uses import Incompatibility, REGISTRY, incompatibilities
    from looper.agents.profile_registry import Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec
    from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, VendorType
    from looper.agents.runtimes.dsh import DshMcpConfig, DshRuntime, mcp_config
    from looper.agents.runtimes.dsh_runner import DshRunnerRuntime
    from looper.agents.runtimes.pi import PiRuntime
    from looper.agents.runtimes.pi_runner import PiRunnerRuntime

    explorer = next(use for use in REGISTRY if use.id == "explorer")
    dsh_runner = DshRunnerRuntime(None, dsh=None)
    pi_runner = PiRunnerRuntime(None, pi=None)
    assert dsh_runner.explorer_run_command is True
    assert pi_runner.explorer_run_command is False
    assert mcp_config(EMPTY_LIBRARY, role="explorer") == DshMcpConfig((), {})

    ds_provider = ProviderSpec("prov-ds", "DeepSeek", VendorType.DEEPSEEK, AuthKind.API_KEY)
    ds_model = ModelSpec("model-ds", ds_provider.id, "deepseek-flash[1m]", ApiProtocol.ANTHROPIC_MESSAGES)
    ds_ep = Endpoint(ds_provider.id, ApiProtocol.ANTHROPIC_MESSAGES, "https://api.deepseek.com/anthropic")
    ds_profile = ResolvedAgentProfile(
        "agent-ds", "dsh/deepseek-flash",
        RuntimeSpec("rt-dsh", "dsh", "dsh", "", dsh_runner.capabilities),
        ds_model.id, resolved_model=ResolvedModel(ds_model, ds_provider, ds_ep),
    )
    monkeypatch.setitem(ADAPTERS, "dsh", dsh_runner)
    assert incompatibilities(explorer, ds_profile, present=frozenset({ds_provider.id})) == ()

    pi_provider = ProviderSpec("prov-pi", "Pi", VendorType.CUSTOM, AuthKind.API_KEY)
    pi_model = ModelSpec("model-pi", pi_provider.id, "gpt-6-sol", ApiProtocol.OPENAI_RESPONSES)
    pi_ep = Endpoint(pi_provider.id, ApiProtocol.OPENAI_RESPONSES, "http://127.0.0.1:9/v1")
    pi_profile = ResolvedAgentProfile(
        "agent-pi", "pi/gpt",
        RuntimeSpec("rt-pi", "pi", "pi", "", PiRuntime().capabilities),
        pi_model.id, resolved_model=ResolvedModel(pi_model, pi_provider, pi_ep),
    )
    monkeypatch.setitem(ADAPTERS, "pi", pi_runner)
    assert incompatibilities(explorer, pi_profile, present=frozenset({pi_provider.id})) == (
        Incompatibility.RUNTIME_LACKS_CLI_COMMAND,
    )
