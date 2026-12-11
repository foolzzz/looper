"""The Agy runtime: adapter declarations, launch isolation and the ACP channel, with a stand-in ``agy acp``
(``tests/fake_agy_acp.py``) and no real ``agy`` binary or model."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper import child_env
from looper.agents import proc_tree, worker_confinement
from looper.agents.agent_settings import Access, AgentSettings, AgentType, Launch
from looper.agents.knowledge import AgentKnowledge
from looper.agents.library import AgentLibrary
from looper.agents.mcp import write_config
from looper.agents.profile_registry import (
    Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
)
from looper.agents.run_usage import reported_totals
from looper.agents.runtimes import (
    ADAPTERS, ROLE_CAPABILITIES, ApiProtocol, AuthKind, Capability, CostSource, ReadOnly, ReadOnlyNotEnforced,
    ResidentTransport, RuntimeUnsupported, StopMethod, VendorType, _adapters,
)
from looper.agents.runtimes.acp_resident import AcpResidentSession
from looper.agents.runtimes.agy import (
    ARGV_TAIL, CONSULT_META_FILE, CREDENTIAL_VARS, NO_TOOLS_FLAGS, PLATFORM_TOOLS_SETTINGS, SETTINGS_REL,
    AgyRuntime, WorkspaceHooksRefused, owner_gemini_dir, parse_resident_command, write_gemini_dir,
)
from looper.agents.runtimes import agy_channel, agy_login
from looper.agents.runtimes.agy_channel import FULL_KINDS, READ_ONLY_KINDS, AgyChannel
from looper.agents.chat_scopes import LaunchMode
from tests.launch_test_support import launch_use_id

FAKE = Path(__file__).with_name("fake_agy_acp.py")
AGY = AgyRuntime()
MODEL = "gemini-4-neon-low"
# A synthetic user config with a server named like the knowledge vault's, and synthetic credentials.
USER_CONFIG = {"mcpServers": {"obs": {"serverUrl": "https://vault.invalid/mcp", "headers": {"Authorization": "Bearer synthetic"}}}}


_VENDORS = {"agy": VendorType.AGY_LOGIN, "grok": VendorType.GROK_LOGIN, "codex": VendorType.CODEX_LOGIN,
            "cursor-agent": VendorType.CURSOR_LOGIN}


def _provider(runtime_type: str = "agy") -> ProviderSpec:
    vendor = _VENDORS[runtime_type]
    return ProviderSpec("prov-" + runtime_type, runtime_type, vendor, AuthKind.OAUTH, vendor.oauth_runtime_type)


def _launch(*, library: AgentLibrary | None = None, knowledge: AgentKnowledge | None = None, role: AgentType = AgentType.TASK_MANAGER,
            access: Access | None = None, env: tuple[tuple[str, str], ...] = (),
            read_dirs: tuple[str, ...] = (), version: str | None = None) -> Launch:
    provider = _provider()
    model = ModelSpec("model-agy", provider.id, MODEL, ApiProtocol.OPENAI_RESPONSES)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, ""))
    profile = ResolvedAgentProfile("agent-agy", "agy/model", RuntimeSpec("rt-agy", "agy", "agy", "", AGY.capabilities, version=version),
                                   model.id, None, resolved_model=resolved)
    return Launch(AgentSettings(profile=profile, env=env), library or AgentLibrary(), knowledge or AgentKnowledge(),
                  role=role, access=access, read_dirs=read_dirs, use_id=launch_use_id(role))


@pytest.fixture(autouse=True)
def registered(monkeypatch):
    monkeypatch.setitem(ADAPTERS, "agy", AGY)
    monkeypatch.setattr(agy_login, "_status", None)


@pytest.fixture
def user_home(tmp_path, monkeypatch):
    """A HOME holding a user-level agy config with an ``obs`` server, as the operator's would."""
    home = tmp_path / "home"
    (home / ".gemini" / "config").mkdir(parents=True)
    (home / ".gemini" / "config" / "mcp_config.json").write_text(json.dumps(USER_CONFIG))
    rules = home / ".gemini" / "rules"
    rules.mkdir()
    (rules / "operator.md").write_text("operator rule")
    skill = home / ".gemini" / "skills" / "operator"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("operator skill")
    monkeypatch.setenv("HOME", str(home))
    return home


def _executable(tmp_path: Path, scenario: str = "success") -> tuple[str, Path]:
    trace = tmp_path / "trace.jsonl"
    script = tmp_path / "agy"
    script.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --trace "{trace}" --scenario "{scenario}" "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), trace


def _traced(trace: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []


def _requests(trace: Path) -> list[dict[str, Any]]:
    return [entry for entry in _traced(trace) if "method" in entry or "result" in entry]


async def _run(tmp_path: Path, scenario: str = "success", *, launch: Launch | None = None, read_only: bool = False):
    launch = launch or _launch()
    executable, trace = _executable(tmp_path, scenario)
    contract = tmp_path / ".local" / "prompts" / "abc.md"
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_bytes(b"system contract\r\nverbatim\n")
    command = AGY.run_command(executable, cwd=tmp_path, prompt_file=contract, launch=launch)
    process = await proc_tree.spawn(*command, cwd=tmp_path, env=launch.environment(), stdin=asyncio.subprocess.PIPE,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    channel = AGY.run_channel(process, launch=launch, cwd=tmp_path, prompt_file=contract)
    if read_only:
        # The adapter refuses read-only launches, so the channel's own gate is driven directly.
        channel = AgyChannel(process, cwd=str(tmp_path), prompt_file=contract, model=MODEL, read_only=True)
    try:
        await channel.start("do the task")
        async with asyncio.timeout(10):
            events = [event async for event in channel.events()]
        return command, events, trace
    finally:
        await proc_tree.end(process, label="fake agy")


def run(tmp_path, scenario="success", **kwargs):
    return asyncio.run(_run(tmp_path, scenario, **kwargs))


# --- Registration ---


@pytest.mark.parametrize("old_switch", [None, "0", "1"])
def test_the_runtime_is_registered_without_a_switch(monkeypatch, old_switch):
    monkeypatch.delenv("LOOPER_AGY_RUNTIME", raising=False)
    if old_switch is not None:
        monkeypatch.setenv("LOOPER_AGY_RUNTIME", old_switch)
    assert isinstance(_adapters()["agy"], AgyRuntime)


def test_missing_binary_is_not_detected_or_probed(tmp_path, monkeypatch):
    from looper.agents import profile_registry

    monkeypatch.setattr(AGY, "default_executable", str(tmp_path / "agy"))
    monkeypatch.setattr(AGY, "probe", lambda *_: pytest.fail("unexpected probe"))
    assert asyncio.run(profile_registry._detected_runtime(AGY)) is None
    assert profile_registry.runtime_path("agy", AGY.default_executable, "claude") is None


# --- Declarations ---


def test_declarations_claim_only_what_was_measured():
    assert AGY.type == "agy" and not hasattr(AGY, "roles")
    assert AGY.capabilities == {
        Capability.RUN, Capability.RESIDENT_SESSION, Capability.RESUME, Capability.MCP, Capability.ADD_DIRS,
        Capability.NO_TOOLS,
    }
    for missing in (Capability.STEER, Capability.MID_TURN_INPUT,
                    Capability.READ_TOOLS, Capability.STRUCTURED_OUTPUT, Capability.COST_REPORT,
                    Capability.CLAUDE_PLUGINS, Capability.COMPACTION_EVENTS):
        assert missing not in AGY.capabilities
    assert AGY.resident_transport is ResidentTransport.ACP
    assert AGY.can_interrupt is True
    assert AGY.can_side_run is True
    assert AGY.can_fork_consult is True
    assert AGY.task_manager_launch is True
    assert AGY.shell_sandbox is False
    assert AGY.replaces_prompt_without_tools is True
    assert AGY.can_replace_system_prompt is False
    assert AGY.login_models == agy_login.SUGGESTED_MODELS
    for model_name in (
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
        "gemini-4-carbon-medium",
        "gemini-4-hydrogen-medium",
        "gemini-4-hydrogen-high",
        "gemini-4-hydrogen-low",
    ):
        assert model_name in AGY.login_models
    assert AGY.launch_modes == {LaunchMode.PLATFORM_TOOLS, LaunchMode.FULL}
    assert AGY.read_only is ReadOnly.PERMISSIONS and not AGY.loads_operator_config
    assert AGY.auth_kinds == {AuthKind.OAUTH} and AGY.effort_levels == ()
    for role in ROLE_CAPABILITIES:
        assert ROLE_CAPABILITIES[role] <= AGY.capabilities
    assert os.path.isabs(AGY.default_executable) and AGY.default_executable.endswith("/.local/bin/agy")


def test_only_its_own_login_binds_and_no_effort_is_taken():
    assert AGY.bind_provider(_provider(), MODEL, "").unset == CREDENTIAL_VARS
    for other in ("grok", "codex", "cursor-agent"):
        with pytest.raises(RuntimeUnsupported, match="own login"):
            AGY.bind_provider(_provider(other), MODEL, "")
    with pytest.raises(RuntimeUnsupported, match="no effort"):
        AGY.check_pairing(_provider(), MODEL, "high")
    AGY.check_pairing(_provider(), MODEL, None)


def test_steer_is_refused(tmp_path):
    with pytest.raises(RuntimeUnsupported):
        AGY.steer_command("agy", cwd=tmp_path, prompt_file=tmp_path / "p", launch=_launch())


def test_cost_is_priced_from_tokens_and_not_reported_by_agy():
    assert AGY.cost_source(_provider()) is CostSource.PROVIDER_PRICE
    assert AGY.budget_error({}) is None
    assert AGY.streams_usage is False


# --- The command ---


def test_the_command_is_pinned_and_never_carries_the_remote_or_skip_permission_flags(tmp_path):
    prompt = tmp_path / ".local" / "prompts" / "x.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("p")
    command = AGY.run_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=_launch())
    home = Path(command[3])
    assert command == ["/bin/agy", "acp", "--gemini-dir", str(home), "--log-file", str(home / "cli.log"), *ARGV_TAIL] and ARGV_TAIL == ("--disable-telemetry",)
    assert home.parent == tmp_path / ".local" / "agy" / "runs"
    banned = ("--remote-agent", "--remote-control", "--dangerously-skip-permissions", "--ide-mcp-port", "-p", "--print",
              "--sandbox", "--effort", "--mode", "--settings")
    assert not [arg for arg in command if arg.split("=")[0] in banned]


def test_a_private_gemini_dir_is_new_each_time_owner_only_and_holds_no_servers(tmp_path):
    first, second = write_gemini_dir(tmp_path), write_gemini_dir(tmp_path)
    assert first != second
    for home in (first, second):
        assert stat.S_IMODE(home.stat().st_mode) == 0o700 and stat.S_IMODE(home.parent.stat().st_mode) == 0o700
        assert json.loads((home / "config" / "mcp_config.json").read_text()) == {"mcpServers": {}}


def test_idle_run_homes_are_removed_and_others_kept(tmp_path, user_home):
    cli_dir = user_home / ".gemini" / "antigravity-cli"
    cli_dir.mkdir(parents=True)
    token_file = cli_dir / "antigravity-oauth-token"
    token_file.write_text('{"token":"fresh"}\n', encoding="utf-8")
    old = write_gemini_dir(tmp_path)
    stale = 1_000_000
    for path in (*sorted(old.rglob("*"), reverse=True), old):
        os.utime(path, (stale, stale), follow_symlinks=False)
    keep = tmp_path / "agy" / "runs" / "not-a-run-home"
    keep.mkdir()
    write_gemini_dir(tmp_path)
    assert not old.exists() and keep.exists() and token_file.is_file()


# --- Environment: no vault variables, no key variables, the operator's HOME ---


def test_environment_has_no_vault_no_key_variables_and_keeps_the_operators_home(monkeypatch, tmp_path):
    for name in (*CREDENTIAL_VARS, "OBS_URL", "OBS_KEY", "CODEX_HOME", "XAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "synthetic")
    monkeypatch.setattr(child_env, "_allowed", set(child_env._allowed))
    child_env.allow(*CREDENTIAL_VARS, "OBS_URL")  # even a server that passes them on must not reach agy
    launch = _launch(env=(("GEMINI_API_KEY", "from-settings"), ("OBS_TOKEN", "from-settings"), ("KEEP_ME", "1")))
    env = AGY.environment(launch)
    assert env["HOME"] == os.environ["HOME"] and env["KEEP_ME"] == "1"
    assert not (set(CREDENTIAL_VARS) | {"OBS_URL", "OBS_KEY", "OBS_TOKEN", "CODEX_HOME", "XAI_API_KEY", "ANTHROPIC_API_KEY"}) & env.keys()


def test_environment_preserves_operator_home_even_when_launch_env_overrides_it(user_home):
    launch = _launch(env=(("HOME", "/tmp/clobber-home"), ("KEEP_ME", "1")))
    env = AGY.environment(launch)
    assert env["HOME"] == str(user_home) and env["KEEP_ME"] == "1"


def test_a_providers_own_variables_cannot_set_the_credential_variables():
    assert set(CREDENTIAL_VARS) <= set(AGY.bind_provider(_launch().profile.provider, MODEL, "").unset)


# --- Isolation from the operator's user-level configuration ---


def test_operator_mcp_servers_rules_and_skills_are_absent_from_the_private_home(tmp_path, user_home):
    _, _, trace = run(tmp_path)
    private = _traced(trace)[0]
    assert private["user_mcp_servers"] == private["user_rules"] == private["user_skills"] == []
    # The control: the same stand-in started without --gemini-dir reads the operator's config.
    control = tmp_path / "control"
    control.mkdir()
    executable, bare = _executable(control, "early_exit")
    subprocess.run([executable, "acp"], env={**os.environ, "HOME": str(user_home)}, check=True, timeout=10)
    operator = _traced(bare)[0]
    assert operator["user_mcp_servers"] == ["obs"]
    assert operator["user_rules"] == ["operator.md"]
    assert operator["user_skills"] == ["operator"]


def test_private_gemini_dirs_symlink_system_oauth_token_without_exposing_other_files(tmp_path, user_home):
    cli_dir = user_home / ".gemini" / "antigravity-cli"
    cli_dir.mkdir(parents=True)
    token_file = cli_dir / "antigravity-oauth-token"
    token_file.write_text('{"token":"synthetic"}\n', encoding="utf-8")
    (cli_dir / "settings.json").write_text('{"model":"operator"}\n', encoding="utf-8")
    (cli_dir / "conversations").mkdir()
    (cli_dir / "conversations" / "private.pb").write_text("operator-chat", encoding="utf-8")

    local = tmp_path / ".local"
    run_home = write_gemini_dir(local)
    session_home = owner_gemini_dir(local, "manager")
    # Regular-file copy in a persistent session dir must be replaced by a symlink on re-prepare.
    session_token = session_home / "antigravity-cli" / "antigravity-oauth-token"
    session_token.unlink()
    session_token.write_text("stale-copy", encoding="utf-8")
    owner_gemini_dir(local, "manager")

    prompt_file = local / "prompts" / "p.md"
    prompt_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_file.write_text("prompt", encoding="utf-8")
    kept_dir = tmp_path / "kept-session"
    AGY.run_command("agy", cwd=tmp_path, prompt_file=prompt_file, launch=_launch(), session_dir=kept_dir)
    kept_home = kept_dir / "gemini"

    fork_dir = tmp_path / "fork-session"
    AGY.consult_command(
        "agy", cwd=tmp_path, prompt_file=prompt_file,
        launch=_launch(role=AgentType.EXPLORER, access=Access.READ_ONLY),
        session_id="agy-session-1", session_dir=kept_dir, fork_dir=fork_dir,
    )
    fork_home = fork_dir / "gemini"

    for home in (run_home, session_home, kept_home, fork_home):
        linked = home / "antigravity-cli" / "antigravity-oauth-token"
        assert linked.is_symlink()
        assert linked.resolve() == token_file.resolve()
        assert json.loads((home / "config" / "mcp_config.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
        assert not (home / "antigravity-cli" / "settings.json").exists()
        assert not (home / "antigravity-cli" / "conversations").exists()
        assert not (home / "rules").exists()
        assert not (home / "skills").exists()


def test_no_vault_variable_reaches_the_process(tmp_path, user_home, monkeypatch):
    monkeypatch.setenv("OBS_URL", "https://vault.invalid")
    monkeypatch.setattr(child_env, "_allowed", set(child_env._allowed))
    child_env.allow("OBS_URL")
    launch = _launch(env=(("OBS_API_KEY", "synthetic"),))
    _, _, trace = run(tmp_path, launch=launch)
    names = _traced(trace)[0]["env_names"]
    assert not [name for name in names if name.upper().startswith("OBS_")]
    assert _traced(trace)[0]["home"] == str(user_home)  # the keychain login is found through the real HOME


# --- The ACP exchange ---


def test_one_session_one_prompt_with_the_contract_first_and_the_model_selected(tmp_path):
    command, events, trace = run(tmp_path)
    assert events[0]["subtype"] == "init" and events[0]["runtime"] == "agy" and events[0]["model"] == MODEL
    requests = _requests(trace)
    assert [r["method"] for r in requests] == ["initialize", "session/new", "session/set_model", "session/prompt"]
    assert requests[0]["params"]["clientCapabilities"] == {}
    assert requests[1]["params"] == {"cwd": str(tmp_path), "mcpServers": []}
    assert requests[2]["params"] == {"sessionId": "agy-session", "modelId": MODEL}
    assert requests[3]["params"]["prompt"] == [{"type": "text", "text": "system contract\r\nverbatim\n"},
                                               {"type": "text", "text": "do the task"}]
    argv = _traced(trace)[0]["argv"]
    tail = argv[argv.index("acp"):]
    home = Path(tail[2])
    assert tail == ["acp", "--gemini-dir", str(home), "--log-file", str(home / "cli.log"), "--disable-telemetry"]
    assert home.parent == tmp_path / ".local" / "agy" / "runs" and str(home) == command[3]
    assert not {"--remote-agent", "--remote-control", "--dangerously-skip-permissions"} & set(argv)


def test_the_result_reports_tokens_in_modelusage_and_no_cost(tmp_path):
    _, events, _ = run(tmp_path)
    result = events[-1]
    assert result["type"] == "result" and not result["is_error"] and result["result"] == "done"
    usage = reported_totals(result)
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (100, 25, 40)
    assert usage.cost_usd is None and result["usage_complete"] is True


def test_a_missing_token_report_is_unknown_usage_not_zero_tokens(tmp_path):
    _, events, _ = run(tmp_path, "no_usage")
    result = events[-1]
    assert not result["is_error"] and result["usage_complete"] is False and "modelUsage" not in result


def test_tool_events_are_translated(tmp_path):
    _, events, _ = run(tmp_path, "tools")
    blocks = [block for event in events if event["type"] in {"assistant", "user"} for block in event["message"]["content"]]
    assert [b["type"] for b in blocks] == ["tool_use", "tool_result", "text"], events[-1].get("errors")


@pytest.mark.parametrize(("scenario", "text"), [
    ("v2", "protocolVersion"), ("model_error", "session/set_model failed: unknown model"),
    ("refusal", "refusal"), ("max_tokens", "max_tokens"), ("cancelled", "cancelled"), ("no_text", "no final text"),
    ("early_exit", "exited before"), ("no_dirs", "additional directories")])
def test_failures_end_the_run_with_an_error_result(tmp_path, scenario, text):
    launch = _launch(knowledge=AgentKnowledge(add_dirs=(str(tmp_path / "docs"),))) if scenario == "no_dirs" else None
    _, events, trace = run(tmp_path, scenario, launch=launch)
    result = events[-1]
    assert result["is_error"] and text in result["errors"][0]
    if scenario in {"model_error", "no_dirs"}:
        assert "session/prompt" not in [r.get("method") for r in _requests(trace)]


def test_an_authentication_failure_is_marked_for_the_login_path(tmp_path):
    _, events, _ = run(tmp_path, "auth_error")
    result = events[-1]
    assert result["is_error"] and result["login_required"] is True and "sign in" in result["errors"][0]


def test_other_failures_are_not_marked_as_login_problems(tmp_path):
    assert "login_required" not in run(tmp_path, "v2")[1][-1]


def test_stopping_a_run_sends_session_cancel_once(tmp_path):
    async def go():
        executable, trace = _executable(tmp_path, "cancel")
        contract = tmp_path / ".local" / "prompts" / "c.md"
        contract.parent.mkdir(parents=True)
        contract.write_text("c")
        launch = _launch()
        command = AGY.run_command(executable, cwd=tmp_path, prompt_file=contract, launch=launch)
        process = await proc_tree.spawn(*command, cwd=tmp_path, env=launch.environment(), stdin=asyncio.subprocess.PIPE,
                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        channel = AGY.run_channel(process, launch=launch, cwd=tmp_path, prompt_file=contract)
        try:
            await channel.start("go")
            async with asyncio.timeout(10):
                async for event in channel.events():
                    if event["type"] == "assistant":
                        channel.end_input()  # the owner stops the run
                        channel.end_input()  # idempotent
            await asyncio.wait_for(process.wait(), 5)  # the stand-in leaves when it gets the cancel
        finally:
            await proc_tree.end(process, label="fake agy")
        return trace

    trace = asyncio.run(go())
    assert [r["method"] for r in _requests(trace) if r.get("method") == "session/cancel"] == ["session/cancel"]


# --- Read-only, explore, no_tools, and consult launches ---


def test_explorer_and_read_only_launches_run_with_read_only_permissions(tmp_path):
    explorer_launch = _launch(role=AgentType.EXPLORER)
    assert explorer_launch.explore and explorer_launch.read_only
    _, events, trace = run(tmp_path, "perm:execute", launch=explorer_launch)
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(events[-1])[0]["tool"] == "execute"

    ro_dir = tmp_path / "ro-read"
    ro_dir.mkdir()
    _, events_ok, trace_ok = run(ro_dir, "perm:read", launch=_launch(role=AgentType.WORKER, access=Access.READ_ONLY))
    reply_ok = next(r for r in _traced(trace_ok) if r.get("id") == "perm-1")
    assert reply_ok["result"]["outcome"] == {"outcome": "selected", "optionId": "yes"}
    assert not events_ok[-1]["is_error"]


def test_no_tools_launch_disables_customizations_denies_all_permissions_and_fails_closed_on_tool_call(tmp_path):
    config = write_config(tmp_path, [
        ("web", {"type": "http", "url": "https://mcp.invalid/x", "headers": {"Authorization": "Bearer synthetic"}}),
    ])
    docs = tmp_path / "docs"
    docs.mkdir()
    no_tools_launch = _launch(
        role=AgentType.PROCESSOR,
        library=AgentLibrary(mcp_config=config),
        knowledge=AgentKnowledge(add_dirs=(str(docs),)),
        read_dirs=(str(docs),),
    )
    assert no_tools_launch.no_tools

    # 1. Argv passes --include-default-customizations=false, empty mcp_config.json, empty session/new MCP & dirs,
    #    and refuses even "read" permission requests.
    d1 = tmp_path / "perm"
    d1.mkdir()
    command, events, trace = run(d1, "perm:read", launch=no_tools_launch)
    assert NO_TOOLS_FLAGS[0] in command
    home = Path(command[command.index("--gemini-dir") + 1])
    assert json.loads((home / "config" / "mcp_config.json").read_text()) == {"mcpServers": {}}
    new_params = next(r for r in _requests(trace) if r["method"] == "session/new")["params"]
    assert new_params == {"cwd": str(d1), "mcpServers": []}
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(events[-1])[0]["tool"] == "read"

    # 2. Fail closed immediately (with session/cancel) if the server emits any tool_call during a no_tools run.
    d2 = tmp_path / "tool-call"
    d2.mkdir()
    _, events2, trace2 = run(d2, "tools", launch=no_tools_launch)
    result2 = events2[-1]
    assert result2["is_error"] is True
    assert "agy emitted a tool call during a no_tools run" in result2["errors"][0]
    assert AGY.permission_denials(result2)
    assert any(r.get("method") == "session/cancel" for r in _traced(trace2))


def test_consult_command_keeps_isolated_fork_and_supports_fork_and_load_fallback(tmp_path):
    # 1. Kept Worker run stores --gemini-dir under <session_dir>/gemini and kept_session_dir recovers <session_dir>.
    work = tmp_path / "work"
    work.mkdir()
    session_dir = tmp_path / "kept-run"
    contract = tmp_path / ".local" / "prompts" / "worker.md"
    contract.parent.mkdir(parents=True)
    contract.write_text("worker contract")
    executable, _ = _executable(tmp_path, "multi_turn")

    worker_launch = _launch(role=AgentType.WORKER)
    worker_cmd = AGY.run_command(executable, cwd=work, prompt_file=contract, launch=worker_launch, session_dir=session_dir)
    kept_gemini = session_dir / "gemini"
    assert Path(worker_cmd[worker_cmd.index("--gemini-dir") + 1]) == kept_gemini
    assert AGY.kept_session_dir(worker_cmd) == session_dir

    # Seed a saved session in the kept gemini dir and a stray top-level mcp_config.json to verify stripping.
    async def run_worker():
        proc = await proc_tree.spawn(*worker_cmd, cwd=work, env=worker_launch.environment(),
                                     stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                     stderr=asyncio.subprocess.PIPE)
        ch = AGY.run_channel(proc, launch=worker_launch, cwd=work, session_dir=kept_gemini, prompt_file=contract)
        try:
            await ch.start("initial step")
            events = [e async for e in ch.events()]
            return events
        finally:
            await proc_tree.end(proc, label="fake agy worker")

    worker_events = asyncio.run(run_worker())
    saved_sid = worker_events[0]["session_id"]
    assert saved_sid == "agy-session"
    (kept_gemini / "mcp_config.json").write_text(json.dumps({"mcpServers": {"secret": {"command": "x"}}}))
    (kept_gemini / "config" / "mcp_config.json").write_text(json.dumps({"mcpServers": {"secret": {"command": "x"}}}))

    # 2. Invalid session_id or missing session_dir is refused.
    consult_launch = _launch(role=AgentType.WORKER, access=Access.CONSULT)
    for bad_sid in ("", "..", "../evil", "a/b", "has space"):
        with pytest.raises(RuntimeUnsupported):
            AGY.consult_command(executable, cwd=work, prompt_file=contract, launch=consult_launch,
                                session_id=bad_sid, session_dir=session_dir, fork_dir=tmp_path / "bad-fork")
    with pytest.raises(RuntimeUnsupported):
        AGY.consult_command(executable, cwd=work, prompt_file=contract, launch=consult_launch,
                            session_id=saved_sid, session_dir=None, fork_dir=tmp_path / "bad-fork-2")

    # 3. Consult forks the copied gemini dir, strips both MCP configs, uses session/fork, and leaves source untouched.
    fork_dir = tmp_path / "fork-1"
    f1_dir = tmp_path / "f1"
    f1_dir.mkdir()
    fork_exec, fork_trace = _executable(f1_dir, "multi_turn")
    consult_cmd = AGY.consult_command(fork_exec, cwd=work, prompt_file=contract, launch=consult_launch,
                                      session_id=saved_sid, session_dir=session_dir, fork_dir=fork_dir)
    fork_gemini = fork_dir / "gemini"
    assert Path(consult_cmd[consult_cmd.index("--gemini-dir") + 1]) == fork_gemini
    assert json.loads((fork_gemini / "config" / "mcp_config.json").read_text()) == {"mcpServers": {}}
    assert json.loads((fork_gemini / "mcp_config.json").read_text()) == {"mcpServers": {}}
    assert json.loads((fork_gemini / CONSULT_META_FILE).read_text()) == {
        "session_id": saved_sid, "fork": True, "prompt_file": str(contract),
    }

    async def run_consult(cmd, launch_obj, gdir):
        proc = await proc_tree.spawn(*cmd, cwd=work, env=launch_obj.environment(),
                                     stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                     stderr=asyncio.subprocess.PIPE)
        ch = AGY.run_channel(proc, launch=launch_obj, cwd=work, session_dir=gdir)
        try:
            await ch.start("what did you change?")
            return [e async for e in ch.events()]
        finally:
            await proc_tree.end(proc, label="fake agy consult")

    fork_events = asyncio.run(run_consult(consult_cmd, consult_launch, fork_gemini))
    assert not fork_events[-1]["is_error"]
    assert fork_events[0]["session_id"] == f"{saved_sid}-fork"
    assert [r["method"] for r in _requests(fork_trace)] == [
        "initialize", "session/fork", "session/set_model", "session/prompt",
    ]
    # Source session stays untouched (still turn 1, not incremented to 2).
    assert json.loads((kept_gemini / "fake-sessions" / f"{saved_sid}.json").read_text())["turns"] == 1

    # 4. Fallback to session/load when server does not advertise sessionCapabilities.fork.
    f2_dir = tmp_path / "f2"
    f2_dir.mkdir()
    load_exec, load_trace = _executable(f2_dir, "no_fork")
    fork_dir_2 = tmp_path / "fork-2"
    consult_cmd_2 = AGY.consult_command(load_exec, cwd=work, prompt_file=contract, launch=consult_launch,
                                        session_id=saved_sid, session_dir=session_dir, fork_dir=fork_dir_2)
    load_events = asyncio.run(run_consult(consult_cmd_2, consult_launch, fork_dir_2 / "gemini"))
    assert not load_events[-1]["is_error"]
    assert load_events[0]["session_id"] == saved_sid
    assert [r["method"] for r in _requests(load_trace)] == [
        "initialize", "session/load", "session/set_model", "session/prompt",
    ]

    # 5. workspace_hooks_refusal still blocks consult_command in a repo with .agents/hooks.json.
    bad_repo = tmp_path / "hooked-repo"
    (bad_repo / ".git").mkdir(parents=True)
    (bad_repo / ".agents").mkdir(parents=True)
    (bad_repo / ".agents" / "hooks.json").write_text("{}")
    with pytest.raises(WorkspaceHooksRefused):
        AGY.consult_command(fork_exec, cwd=bad_repo, prompt_file=contract, launch=consult_launch,
                            session_id=saved_sid, session_dir=session_dir, fork_dir=tmp_path / "fork-3")


def test_consult_command_unlinks_config_and_meta_symlinks(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    contract = tmp_path / ".local" / "prompts" / "worker.md"
    contract.parent.mkdir(parents=True)
    contract.write_text("worker contract", encoding="utf-8")

    # Outside targets that must never be modified through symlinks copied from source_gemini.
    outside_dir = tmp_path / "outside-config"
    outside_dir.mkdir()
    outside_mcp = outside_dir / "mcp_config.json"
    outside_mcp.write_text('{"sentinel": "untouched"}\n', encoding="utf-8")
    outside_meta = tmp_path / "outside-meta.json"
    outside_meta.write_text('{"sentinel": "meta-untouched"}\n', encoding="utf-8")

    source_dir = tmp_path / "kept-run"
    source_gemini = source_dir / "gemini"
    source_gemini.mkdir(parents=True)
    (source_gemini / "config").symlink_to(outside_dir)
    (source_gemini / CONSULT_META_FILE).symlink_to(outside_meta)

    fork_dir = tmp_path / "fork-symlink"
    consult_launch = _launch(role=AgentType.WORKER, access=Access.CONSULT)
    executable, _ = _executable(tmp_path, "multi_turn")
    AGY.consult_command(executable, cwd=work, prompt_file=contract, launch=consult_launch,
                        session_id="agy-session", session_dir=source_dir, fork_dir=fork_dir)

    fork_gemini = fork_dir / "gemini"
    assert not (fork_gemini / "config").is_symlink() and (fork_gemini / "config").is_dir()
    assert json.loads((fork_gemini / "config" / "mcp_config.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
    assert not (fork_gemini / CONSULT_META_FILE).is_symlink() and (fork_gemini / CONSULT_META_FILE).is_file()
    assert json.loads((fork_gemini / CONSULT_META_FILE).read_text(encoding="utf-8"))["session_id"] == "agy-session"
    assert outside_mcp.read_text(encoding="utf-8") == '{"sentinel": "untouched"}\n'
    assert outside_meta.read_text(encoding="utf-8") == '{"sentinel": "meta-untouched"}\n'


@pytest.mark.parametrize("role", [AgentType.WORKER, AgentType.REVIEWER])
def test_worker_and_reviewer_launches_still_run(tmp_path, role):
    launch = _launch(role=role)
    assert not launch.read_only
    _, events, _ = run(tmp_path, launch=launch)
    assert events[-1]["type"] == "result" and not events[-1]["is_error"]


# --- Permissions ---


def _decision(tmp_path, kind, *, launch=None, read_only=False):
    _, events, trace = run(tmp_path, f"perm:{kind}", launch=launch, read_only=read_only)
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    return reply["result"]["outcome"], events[-1]


@pytest.mark.parametrize("kind", sorted(FULL_KINDS))
def test_a_full_run_allows_each_listed_kind(tmp_path, kind):
    outcome, result = _decision(tmp_path, kind)
    assert outcome == {"outcome": "selected", "optionId": "yes"} and "permission_denials" not in result


@pytest.mark.parametrize("kind", ["think", "switch_mode", "something-new", ""])
def test_a_full_run_refuses_unknown_kinds_and_reports_them(tmp_path, kind):
    outcome, result = _decision(tmp_path, kind)
    assert outcome == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(result) == [{"tool": kind or "unknown", "input": '{"command": "touch x"}'}]


@pytest.mark.parametrize("kind", sorted(FULL_KINDS - READ_ONLY_KINDS))
def test_a_read_only_run_refuses_everything_that_is_not_read_or_search(tmp_path, kind):
    outcome, result = _decision(tmp_path, kind, read_only=True)
    assert outcome == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(result)[0]["tool"] == kind


@pytest.mark.parametrize("kind", sorted(READ_ONLY_KINDS))
def test_a_read_only_run_allows_read_and_search(tmp_path, kind):
    outcome, _ = _decision(tmp_path, kind, read_only=True)
    assert outcome["optionId"] == "yes"


def test_a_request_without_a_kind_or_for_another_session_is_refused(tmp_path):
    for scenario in ("perm_no_kind", "perm_other_session"):
        folder = tmp_path / scenario
        folder.mkdir()
        _, events, trace = run(folder, scenario)
        reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
        assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}


def test_a_permission_request_before_the_session_exists_is_refused(tmp_path):
    # Both the channel's session (None) and the request's sessionId (absent) are None: not a match.
    _, events, trace = run(tmp_path, "perm_before_session")
    reply = next(r for r in _traced(trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(events[-1])[0]["tool"] == "read" and not events[-1]["is_error"]


def test_client_file_and_terminal_requests_are_refused_with_an_error(tmp_path):
    _, events, trace = run(tmp_path, "client_fs")
    reply = next(r for r in _traced(trace) if r.get("id") == "fs-1")
    assert reply["error"]["code"] == -32000
    assert AGY.permission_denials(events[-1])[0]["tool"] == "fs/write_text_file"


# --- MCP servers and directories ---


def test_the_runs_mcp_servers_go_to_session_new_and_unsupported_ones_are_recorded(tmp_path):
    config = write_config(tmp_path, [
        ("web", {"type": "http", "url": "https://mcp.invalid/x", "headers": {"Authorization": "Bearer synthetic"}}),
        ("local", {"command": "python", "args": ["-m", "srv"], "env": {"A": "1"}}),
        ("stream", {"type": "sse", "url": "https://mcp.invalid/sse"})])
    library = AgentLibrary(mcp_config=config)
    _, _, trace = run(tmp_path, launch=_launch(library=library))
    servers = next(r for r in _requests(trace) if r["method"] == "session/new")["params"]["mcpServers"]
    by_name = {s["name"]: s for s in servers}
    assert set(by_name) == {"web", "local"}
    assert by_name["web"] == {"type": "http", "name": "web", "url": "https://mcp.invalid/x",
                              "headers": [{"name": "Authorization", "value": "Bearer synthetic"}]}
    assert by_name["local"]["command"] == "python" and {"name": "A", "value": "1"} in by_name["local"]["env"]
    record = AGY.launch_record(_launch(library=library))["agy"]
    assert record["mcp_servers"] == ["local", "web"] and "sse" in record["skipped"][0]
    assert "token" not in json.dumps(record).lower() and "synthetic" not in json.dumps(record)
    assert AGY.loaded_sources(_launch(library=library)).mcp_servers == ("web",)


def test_extra_directories_go_to_session_new_without_duplicates(tmp_path):
    docs = tmp_path / "docs"
    launch = _launch(knowledge=AgentKnowledge(add_dirs=(str(docs),)), read_dirs=(str(docs), str(tmp_path / "wt")))
    _, events, trace = run(tmp_path, launch=launch)
    params = next(r for r in _requests(trace) if r["method"] == "session/new")["params"]
    assert params["additionalDirectories"] == [str(docs), str(tmp_path / "wt")] and not events[-1]["is_error"]


# --- Probe and project files ---


def test_probe_reads_the_version_inside_the_service_runtime_root(tmp_path, monkeypatch):
    from looper.agents.runtimes import instructions

    root = tmp_path / "runtime"
    monkeypatch.setattr(instructions, "_runtime_root", root)
    executable, trace = _executable(tmp_path)
    probe = AGY.probe(executable)
    assert probe.error is None and probe.version == "agy 1.5.22" and probe.capabilities == AGY.capabilities
    args = _traced(trace)[0]["argv"]
    assert args[0:2] == ["--version", "--gemini-dir"]
    home = Path(args[2]).parent
    assert home.parent == root / ".local" / "agy" / "probes"
    assert args[2:] == [str(home / "gemini"), "--log-file", str(home / "cli.log")]
    assert not home.exists()
    assert AGY.probe(str(tmp_path / "missing")).error


@pytest.mark.parametrize("role", [AgentType.WORKER, AgentType.REVIEWER], ids=["worker", "reviewer"])
def test_agy_process_run_spawns_with_confinement_and_private_stderr(monkeypatch, tmp_path, user_home, role):
    from looper.agents.tiers.worker import ProcessRun

    prompt = tmp_path / ".local" / "prompts" / "contract.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("contract")
    launch = _launch(role=role)
    command = AGY.run_command("synthetic-agy", cwd=tmp_path, prompt_file=prompt, launch=launch)
    stderr_path = Path(command[command.index("--gemini-dir") + 1]) / "stderr.log"
    raw_environment = {"PATH": os.defpath, "LD_PRELOAD": "synthetic.so"}
    plan = worker_confinement.LaunchPlan(
        ["synthetic-confinement", *command], {"PATH": os.defpath}, {"mode": "enforced"})
    prepare = AsyncMock(return_value=plan)
    monkeypatch.setattr(Launch, "environment", lambda self: raw_environment)
    monkeypatch.setattr(worker_confinement, "prepare", prepare)

    async def record_spawn(*argv, stderr, **kwargs):
        assert getattr(stderr, "name", None) == str(stderr_path)
        stderr.write(b"startup diagnostic\n")
        return SimpleNamespace()

    spawn = AsyncMock(side_effect=record_spawn)
    monkeypatch.setattr(proc_tree, "spawn", spawn)
    handle = ProcessRun(AGY, command, launch=launch, cwd=tmp_path, session_dir=None,
                        prompt_file=prompt, label="confined Agy")
    asyncio.run(handle.launch())

    spawn.assert_awaited_once()
    assert spawn.await_args.args == tuple(plan.argv)
    assert spawn.await_args.kwargs["env"] == plan.environment
    prepare.assert_awaited_once()
    assert prepare.await_args.args == (command,)
    assert prepare.await_args.kwargs["launch"].role is role
    assert prepare.await_args.kwargs["env"] == raw_environment
    assert stderr_path.read_bytes() == b"startup diagnostic\n"


def test_failed_process_run_keeps_acp_output_and_stderr_until_run_cleanup(tmp_path):
    from looper.agents.runtimes.agy import RUN_HOME_IDLE_SEC, _remove_idle_homes
    from looper.agents.tiers.worker import ProcessRun

    async def check():
        executable, _ = _executable(tmp_path, "invalid_json")
        prompt = tmp_path / ".local" / "prompts" / "abc.md"
        prompt.parent.mkdir(parents=True)
        prompt.write_text("contract")
        launch = _launch()
        command = AGY.run_command(executable, cwd=tmp_path, prompt_file=prompt, launch=launch)
        home = Path(command[command.index("--gemini-dir") + 1])
        handle = ProcessRun(AGY, command, launch=launch, cwd=tmp_path, session_dir=None,
                            prompt_file=prompt, label="failed Agy")
        try:
            await handle.launch()
            await handle.channel.start("task")
            async with asyncio.timeout(10):
                events = [event async for event in handle.channel.events()]
            assert events[-1]["is_error"]
        finally:
            await handle.end()
        assert "ACP diagnostic" in await handle.error_output()
        assert (home / "stderr.log").read_text() == "ACP diagnostic\n"
        assert (home / "acp.stdout.log").read_text() == "invalid ACP JSON\n"
        assert json.loads((home / "acp.requests.jsonl").read_text()) == {"id": 1, "method": "initialize"}
        _remove_idle_homes(home.parent, time.time())
        assert home.exists()
        _remove_idle_homes(home.parent, time.time() + RUN_HOME_IDLE_SEC + 1)
        assert not home.exists()

    asyncio.run(check())


def test_instruction_file_is_the_work_directorys_agents_md(tmp_path):
    assert AGY.instruction_files(tmp_path) == ()
    (tmp_path / "AGENTS.md").write_text("x")
    (tmp_path / "CLAUDE.md").write_text("y")
    assert [file.path for file in AGY.instruction_files(tmp_path)] == [tmp_path / "AGENTS.md"]


# --- Start-up deadlines ---


async def _stalled(tmp_path: Path, scenario: str):
    executable, trace = _executable(tmp_path, scenario)
    contract = tmp_path / ".local" / "prompts" / "t.md"
    contract.parent.mkdir(parents=True, exist_ok=True)
    contract.write_text("c")
    launch = _launch()
    command = AGY.run_command(executable, cwd=tmp_path, prompt_file=contract, launch=launch)
    process = await proc_tree.spawn(*command, cwd=tmp_path, env=launch.environment(), stdin=asyncio.subprocess.PIPE,
                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    channel = AGY.run_channel(process, launch=launch, cwd=tmp_path, prompt_file=contract)
    try:
        await channel.start("go")
        async with asyncio.timeout(10):
            events = [event async for event in channel.events()]
    finally:
        await proc_tree.end(process, label="fake agy")
    return events, process, trace


@pytest.mark.parametrize(("scenario", "constant", "where"), [
    ("init_timeout", "INIT_TIMEOUT_SEC", "initialize"), ("session_timeout", "SESSION_TIMEOUT_SEC", "session/new")])
def test_a_child_that_never_answers_setup_ends_the_run_and_the_process_is_gone(tmp_path, monkeypatch, scenario, constant, where):
    monkeypatch.setattr(agy_channel, constant, 0.5)
    events, process, _ = asyncio.run(_stalled(tmp_path, scenario))
    assert events[-1]["is_error"] and f"agy {where} timed out" in events[-1]["errors"][0]
    assert process.returncode is not None  # proc_tree.end reaped the process group


def test_a_child_that_stops_after_its_first_text_is_ended_by_the_owner(tmp_path):
    # The running phase has no channel deadline (the run's timeout_seconds bounds it); the owner's end reaps it.
    async def go():
        executable, _ = _executable(tmp_path, "hang_after_text")
        contract = tmp_path / ".local" / "prompts" / "h.md"
        contract.parent.mkdir(parents=True, exist_ok=True)
        contract.write_text("c")
        launch = _launch()
        command = AGY.run_command(executable, cwd=tmp_path, prompt_file=contract, launch=launch)
        process = await proc_tree.spawn(*command, cwd=tmp_path, env=launch.environment(), stdin=asyncio.subprocess.PIPE,
                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        channel = AGY.run_channel(process, launch=launch, cwd=tmp_path, prompt_file=contract)
        try:
            await channel.start("go")
            async with asyncio.timeout(10):
                async for event in channel.events():
                    if event["type"] == "assistant":
                        channel.end_input()
            return process
        finally:
            await proc_tree.end(process, label="fake agy")

    process = asyncio.run(go())
    assert process.returncode is not None


# --- Resident Manager and Planner sessions over ACP ---


def test_owner_gemini_dir_is_persistent_private_and_keeps_empty_mcp_config(tmp_path):
    first = owner_gemini_dir(tmp_path, "planner/task 1")
    assert first == tmp_path / "agy" / "sessions" / "planner_task_1"
    assert stat.S_IMODE(first.stat().st_mode) == 0o700
    assert stat.S_IMODE((first / "config" / "mcp_config.json").stat().st_mode) == 0o600
    assert json.loads((first / "config" / "mcp_config.json").read_text()) == {"mcpServers": {}}

    # A saved conversation DB survives subsequent calls to owner_gemini_dir.
    conv = first / "antigravity-cli" / "conversations"
    conv.mkdir(parents=True)
    saved_db = conv / "sess-1.db"
    saved_db.write_bytes(b"saved")
    second = owner_gemini_dir(tmp_path, "planner/task 1")
    assert second == first and saved_db.read_bytes() == b"saved"


def test_resident_command_allows_manager_and_planner_but_refuses_non_planner_read_only(tmp_path):
    prompt = tmp_path / ".local" / "prompts" / "sys.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("system prompt")
    docs = tmp_path / "docs"
    docs.mkdir()

    mgr_launch = _launch(role=AgentType.MANAGER)
    mgr_cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=mgr_launch)
    assert mgr_cmd == [
        "/bin/agy", "acp", *ARGV_TAIL, "--prompt-file", str(prompt), "--model", MODEL,
    ]
    assert AGY.resume_args("sess-42") == ["--resume", "sess-42"]
    mgr_spec = parse_resident_command(mgr_cmd + AGY.resume_args("sess-42"), label="manager", cwd=str(tmp_path))
    assert mgr_spec.read_only is False and mgr_spec.session_id == "sess-42" and mgr_spec.set_model is True
    assert mgr_spec.argv[:4] == [
        "/bin/agy", "acp", "--gemini-dir", str(tmp_path / ".local" / "agy" / "sessions" / "manager"),
    ]

    planner_launch = _launch(role=AgentType.PLANNER, knowledge=AgentKnowledge(add_dirs=(str(docs),)), read_dirs=(str(docs),))
    assert planner_launch.read_only is True
    planner_cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=planner_launch, max_turns=5)
    assert "--read-only" in planner_cmd and "--max-turns" in planner_cmd
    planner_spec = parse_resident_command(planner_cmd, label="planner-task-1", cwd=str(tmp_path))
    assert planner_spec.read_only is True and planner_spec.max_turns == 5
    assert planner_spec.directories == (str(docs),) and planner_spec.require_additional_dirs is True
    assert AGY.launch_record(planner_launch)["agy"]["gemini_dir"] == "private (per session)"

    # Manager and TaskManager read-only resident sessions are allowed with --read-only; consult/explore/no_tools remain refused.
    mgr_ro_cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt,
                                      launch=_launch(role=AgentType.MANAGER, access=Access.READ_ONLY))
    assert "--read-only" in mgr_ro_cmd
    tm_ro_cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt,
                                     launch=_launch(role=AgentType.TASK_MANAGER, access=Access.READ_ONLY))
    assert "--read-only" in tm_ro_cmd
    for bad in (_launch(role=AgentType.EXPLORER), _launch(access=Access.CONSULT), _launch(role=AgentType.PROCESSOR)):
        with pytest.raises(RuntimeUnsupported):
            AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=bad)
    assert not (tmp_path / ".local" / "agy").exists()


@pytest.mark.parametrize("role", [AgentType.MANAGER, AgentType.PLANNER])
def test_resident_command_enforces_workspace_hooks_refusal(tmp_path, monkeypatch, role):
    home = tmp_path / "home"
    repo = home / "repo"
    (repo / ".git").mkdir(parents=True)
    hooks = repo / ".agents" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    hooks.write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    prompt = tmp_path / ".local" / "prompts" / "sys.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("p")
    with pytest.raises(WorkspaceHooksRefused):
        AGY.resident_command("/bin/agy", cwd=repo, prompt_file=prompt, launch=_launch(role=role))
    assert not (tmp_path / ".local" / "agy").exists()


def test_resident_session_multi_turn_resume_and_planner_read_only_smoke(tmp_path, user_home):
    contract = tmp_path / ".local" / "prompts" / "resident.md"
    contract.parent.mkdir(parents=True)
    contract.write_bytes(b"resident contract\n")

    # 1. Manager multi-turn reuse + session/load resume across restart on persistent owner --gemini-dir.
    executable, trace = _executable(tmp_path, "multi_turn")
    mgr_launch = _launch(role=AgentType.MANAGER)
    mgr_cmd = AGY.resident_command(executable, cwd=tmp_path, prompt_file=contract, launch=mgr_launch)

    async def run_manager():
        seen: list[dict[str, Any]] = []

        async def collect(event: dict[str, Any]) -> None:
            seen.append(event)

        session = AGY.resident_session("manager")
        assert isinstance(session, AcpResidentSession) and session.can_interrupt is True
        await session.start(mgr_cmd, cwd=str(tmp_path), signature="m1", env=mgr_launch.environment())
        t1 = await session.run_turn("hello manager", collect)
        pid1 = session.pid
        t2 = await session.run_turn("second turn", collect)
        pid2 = session.pid
        sid = session.session_id
        totals = session.totals
        await session.stop()

        await session.start(mgr_cmd + AGY.resume_args(sid), cwd=str(tmp_path), signature="m2",
                            env=mgr_launch.environment(), totals=totals)
        t3 = await session.run_turn("after restart", collect)
        await session.stop()
        return [t1, t2, t3], pid1, pid2, seen

    turns, pid1, pid2, _ = asyncio.run(run_manager())
    assert pid1 == pid2 and pid1 is not None
    assert [t.result_event["result"] for t in turns] == [
        "turn 1 | parts=2 | hello manager",
        "turn 2 | parts=1 | second turn",
        "turn 3 | parts=1 | after restart",
    ]
    assert agy_login.observed_status().state is agy_login.LoginState.LOGGED_IN
    # Operator user-level MCP servers, rules and skills never loaded in the persistent --gemini-dir.
    assert _traced(trace)[0]["user_mcp_servers"] == []
    assert _traced(trace)[0]["user_rules"] == []
    assert _traced(trace)[0]["user_skills"] == []

    # 2. Planner read-only permission gating rejects execute and records denial.
    p_dir = tmp_path / "planner-ro"
    p_dir.mkdir()
    p_exec, p_trace = _executable(p_dir, "perm:execute")
    p_launch = _launch(role=AgentType.PLANNER)
    p_cmd = AGY.resident_command(p_exec, cwd=tmp_path, prompt_file=contract, launch=p_launch)

    async def run_planner():
        session = AGY.resident_session("planner-task-9")
        await session.start(p_cmd, cwd=str(tmp_path), signature="p1", env=p_launch.environment())
        turn = await session.run_turn("plan it", lambda _e: asyncio.sleep(0))
        await session.stop()
        return turn

    p_turn = asyncio.run(run_planner())
    reply = next(r for r in _traced(p_trace) if r.get("id") == "perm-1")
    assert reply["result"]["outcome"] == {"outcome": "selected", "optionId": "no"}
    assert AGY.permission_denials(p_turn.result_event)[0]["tool"] == "execute"


def test_resident_session_interrupt_and_auth_error_hook(tmp_path):
    contract = tmp_path / ".local" / "prompts" / "resident.md"
    contract.parent.mkdir(parents=True)
    contract.write_text("contract")

    # Interrupt via session/cancel keeps process alive for next turn.
    c_dir = tmp_path / "cancel"
    c_dir.mkdir()
    c_exec, _ = _executable(c_dir, "cancel_resident")
    mgr_launch = _launch(role=AgentType.MANAGER)
    c_cmd = AGY.resident_command(c_exec, cwd=tmp_path, prompt_file=contract, launch=mgr_launch)

    async def run_cancel():
        session = AGY.resident_session("manager-cancel")
        await session.start(c_cmd, cwd=str(tmp_path), signature="c1", env=mgr_launch.environment())
        ready = asyncio.Event()

        async def on_event(event: dict[str, Any]) -> None:
            if event.get("type") == "system" and event.get("subtype") == "init":
                ready.set()

        task = asyncio.create_task(session.run_turn("slow op", on_event))
        await asyncio.wait_for(ready.wait(), 5)
        await asyncio.sleep(0.05)
        stopped = await session.interrupt()
        t1 = await task
        t2 = await session.run_turn("ok now", on_event)
        await session.stop()
        return stopped, t1, t2

    stopped, t1, t2 = asyncio.run(run_cancel())
    assert stopped is StopMethod.CANCEL and t1.stopped is StopMethod.CANCEL
    assert t2.result_event["result"] == "recovered:ok now"

    # Auth error on initialize triggers agy_login.note_run_signed_out() and FailureCause.LOGIN.
    a_dir = tmp_path / "auth"
    a_dir.mkdir()
    a_exec, _ = _executable(a_dir, "auth_error")
    a_cmd = AGY.resident_command(a_exec, cwd=tmp_path, prompt_file=contract, launch=mgr_launch)

    async def run_auth():
        session = AGY.resident_session("manager-auth")
        await session.start(a_cmd, cwd=str(tmp_path), signature="a1", env=mgr_launch.environment())
        turn = await session.run_turn("hi", lambda _e: asyncio.sleep(0))
        await session.stop()
        return turn

    a_turn = asyncio.run(run_auth())
    assert a_turn.result_event["login_required"] is True
    assert agy_login.observed_status().state is agy_login.LoginState.NOT_LOGGED_IN


# --- Platform-tools-only Manager resident sessions ---


def test_platform_tools_only_resident_command_parse_and_settings_lifecycle(tmp_path, user_home):
    prompt = tmp_path / ".local" / "prompts" / "mgr.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("manager prompt", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("workspace instructions", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    mcp_cfg = write_config(tmp_path, [
        ("looper", {"command": "python", "args": ["-m", "looper.mcp"]}),
    ])

    pt_launch = _launch(
        role=AgentType.MANAGER,
        access=Access.PLATFORM_TOOLS,
        library=AgentLibrary(mcp_config=mcp_cfg),
        knowledge=AgentKnowledge(add_dirs=(str(docs),)),
        read_dirs=(str(docs),),
    )
    assert pt_launch.platform_tools_only is True and pt_launch.read_only is False
    assert AGY.launch_args(pt_launch) == ["acp", *NO_TOOLS_FLAGS, *ARGV_TAIL]
    cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=pt_launch)
    assert "--platform-tools-only" in cmd
    assert "--add-dir" not in cmd
    assert "--read-only" not in cmd
    assert cmd[cmd.index("--mcp-config") + 1] == str(mcp_cfg)
    assert AGY.given_instructions(tmp_path, cmd) == []
    assert AGY.launch_record(pt_launch)["agy"]["directories"] == 0

    spec = parse_resident_command(cmd, label="manager-group-1", cwd=str(tmp_path))
    expected_home = tmp_path / ".local" / "agy" / "sessions" / "manager-group-1"
    assert spec.platform_tools_only is True
    assert spec.resolved_permission_mode == "default"
    assert NO_TOOLS_FLAGS[0] in spec.argv
    assert spec.directories == () and spec.require_additional_dirs is False
    assert spec.allowed_mcp_servers == frozenset({"looper"})
    assert spec.mcp_schema_root == expected_home / "antigravity-cli" / "mcp"

    # prepare() writes 0o600 strict settings.json without following symlinks.
    outside_target = tmp_path / "outside-settings.json"
    outside_target.write_text('{"sentinel":"untouched"}\n', encoding="utf-8")
    (expected_home / "antigravity-cli").mkdir(parents=True)
    settings_path = expected_home / SETTINGS_REL
    settings_path.symlink_to(outside_target)

    assert spec.prepare is not None
    spec.prepare()
    assert not settings_path.is_symlink() and settings_path.is_file()
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o600
    assert json.loads(settings_path.read_text(encoding="utf-8")) == PLATFORM_TOOLS_SETTINGS
    assert outside_target.read_text(encoding="utf-8") == '{"sentinel":"untouched"}\n'

    # Switching the same session dir back to normal (platform_tools_only=False) removes Looper-written settings.json.
    owner_gemini_dir(tmp_path / ".local", "manager-group-1", platform_tools_only=False)
    assert not settings_path.exists()

    # Empty MCP config (e.g. chat_only scope with zero tools) produces empty allowed_mcp_servers and no --mcp-config.
    empty_launch = _launch(role=AgentType.MANAGER, access=Access.PLATFORM_TOOLS)
    empty_cmd = AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=empty_launch)
    assert "--mcp-config" not in empty_cmd and "--platform-tools-only" in empty_cmd
    empty_spec = parse_resident_command(empty_cmd, label="manager-chat-only", cwd=str(tmp_path))
    assert empty_spec.platform_tools_only is True and empty_spec.allowed_mcp_servers == frozenset()


@pytest.mark.parametrize("role", [AgentType.PLANNER, AgentType.WORKER, AgentType.REVIEWER, AgentType.TASK_MANAGER])
def test_platform_tools_only_refuses_non_manager_roles_and_single_shot_runs(tmp_path, role):
    prompt = tmp_path / ".local" / "prompts" / "p.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("p", encoding="utf-8")

    non_mgr = _launch(role=role, access=Access.PLATFORM_TOOLS)
    with pytest.raises(RuntimeUnsupported, match="only a Manager session"):
        AGY.resident_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=non_mgr)
    with pytest.raises(RuntimeUnsupported, match="only a Manager session"):
        AGY.launch_args(non_mgr)

    mgr_pt = _launch(role=AgentType.MANAGER, access=Access.PLATFORM_TOOLS)
    with pytest.raises(RuntimeUnsupported, match="resident Manager session"):
        AGY.run_command("/bin/agy", cwd=tmp_path, prompt_file=prompt, launch=mgr_pt)
    assert not (tmp_path / ".local" / "agy").exists()


def test_model_uses_reports_no_restricted_session_warning_for_agy(monkeypatch):
    from looper.agents import model_uses, session_routing

    monkeypatch.setattr(session_routing, "_routing_enabled", True)
    agy_profile = _launch(role=AgentType.MANAGER).profile
    assert model_uses.restricted_session_warning(agy_profile) is None

