"""The roles a DSH profile serves, and what its tool-less launch does around them.

DSH serves the advisor and its judge (``advice_check``), the outbound check and the two memory roles in a launch
with no tool, and nothing else of the tool-less roles: the processor and the leads check are refused where a
profile is chosen for them and again where they launch. A launch with tools keeps appending to DSH's own system
prompt; only a launch without tools replaces it.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from looper import child_env
from looper.agents import processor, spawn
from looper.agents.agent_settings import NO_HARNESS_ROLES, Access, AgentSettings, AgentType, Launch, SystemPromptMode
from looper.agents.library import EMPTY_LIBRARY
from looper.agents.system_prompt import SystemPrompt
from looper.agents.profile_registry import RegistryError, check_roles, servable_roles, type_view
from looper.agents import runtimes
from looper.agents.runtimes import Capability, adapter, can_replace_for, dsh
from tests.test_dsh_no_tools import AUDIT, STEP, _result, _tool_less
from tests.test_dsh_runtime import PROVIDER, _run_launch

DSH = adapter("dsh")
# What a DSH profile served before its tool-less launch, and the roles opened with it, in two stages.
SERVED_BEFORE = {"manager", "planner", "worker", "explorer", "reviewer"}
OPENED = {"advisor", "advice_check", "outbound_check", "memory_draft", "memory_retro"}
REFUSED = [role.value for role in NO_HARNESS_ROLES if role.value not in OPENED]


def _profile(tmp_path):
    return _run_launch(tmp_path).settings.profile


# --- Which roles ---------------------------------------------------------------------------------------------


def test_the_roles_a_dsh_runtime_serves_are_the_old_ones_and_exactly_the_opened_tool_less_ones():
    old = set(servable_roles(DSH.capabilities - {Capability.NO_TOOLS}, "dsh"))
    assert old == SERVED_BEFORE
    assert set(servable_roles(DSH.capabilities, "dsh")) == SERVED_BEFORE | OPENED
    assert set(type_view(DSH)["roles"]) == SERVED_BEFORE | OPENED
    # The task Manager needs a Claude Code sandbox: DSH does not serve it.
    assert not runtimes.serves_role(DSH, "task_manager")


def test_refused_roles_are_the_two_that_read_other_peoples_messages_as_extracted_items():
    assert set(REFUSED) == {"processor", "leads_check"}


@pytest.mark.parametrize("role", sorted(OPENED | SERVED_BEFORE))
def test_a_dsh_profile_can_be_chosen_for_the_roles_it_serves(tmp_path, role):
    check_roles(_profile(tmp_path), [role])


@pytest.mark.parametrize("role", REFUSED)
def test_a_dsh_profile_is_refused_when_chosen_for_the_processor_or_the_leads_check(tmp_path, role):
    with pytest.raises(RegistryError, match="runs only the"):
        check_roles(_profile(tmp_path), [role])


def test_a_dsh_profile_is_refused_when_chosen_for_the_task_manager_and_the_refusal_does_not_name_it(tmp_path):
    with pytest.raises(RegistryError, match="runs only the") as caught:
        check_roles(_profile(tmp_path), ["task_manager"])
    assert "task_manager" not in str(caught.value).split("runs only the ", 1)[1]


@pytest.mark.parametrize("role", sorted(OPENED))
def test_a_stored_dsh_runtime_without_the_capability_is_refused_for_every_opened_role(tmp_path, role):
    profile = _profile(tmp_path)
    old = replace(profile, runtime=replace(profile.runtime, capabilities=DSH.capabilities - {Capability.NO_TOOLS}))
    with pytest.raises(RegistryError, match="lacks no_tools"):
        check_roles(old, [role])


def _settings(tmp_path) -> AgentSettings:
    return replace(_run_launch(tmp_path).settings, max_budget_usd=1.0)


@pytest.mark.parametrize("role", sorted(OPENED))
def test_a_spawned_run_launches_for_every_opened_role(tmp_path, role):
    settings = _settings(tmp_path)
    launch = Launch(settings, role=AgentType(role), access=Access.ADVISOR)
    assert spawn._problem(settings, launch, role) is None
    assert processor._problem(settings, AgentType(role)) is None
    assert launch.no_tools and can_replace_for(DSH, launch)


@pytest.mark.parametrize("role", REFUSED)
def test_a_spawned_run_is_refused_at_launch_for_the_processor_and_the_leads_check(tmp_path, role):
    settings = _settings(tmp_path)
    launch = Launch(settings, role=AgentType(role), access=None if role == "processor" else Access.ADVISOR)
    assert "runs only the" in spawn._problem(settings, launch, role)
    assert "runs only the" in processor._problem(settings, AgentType(role))


def test_the_roles_check_does_not_change_a_runtime_that_has_no_allowlist(tmp_path):
    from tests.runtime_model_helpers import builtin_launch

    launch = builtin_launch(role=AgentType.ADVISOR, access=Access.ADVISOR)
    assert launch.runtime.result_shapes is None
    assert spawn._problem(launch.settings, launch, "advisor") is None
    assert processor._problem(launch.settings, AgentType.PROCESSOR) is None


# --- The system prompt ---------------------------------------------------------------------------------------


def test_dsh_does_not_claim_it_can_replace_its_prompt_for_launches_with_tools():
    assert DSH.can_replace_system_prompt is False and DSH.replaces_prompt_without_tools is True
    view = type_view(DSH)
    assert view["can_replace_system_prompt"] is False and view["replaces_prompt_without_tools"] is True
    assert type_view(adapter("claude-code"))["replaces_prompt_without_tools"] is False


@pytest.mark.parametrize("role, access", [
    (AgentType.MANAGER, None), (AgentType.PLANNER, None), (AgentType.WORKER, None), (AgentType.REVIEWER, None),
    (AgentType.WORKER, Access.CONSULT), (AgentType.EXPLORER, Access.EXPLORE), (None, None),
], ids=lambda value: getattr(value, "value", str(value)))
def test_a_dsh_launch_with_tools_still_appends_whatever_its_role_asks_for(tmp_path, role, access):
    """The silent-change regression: the Manager's and the Planner's built-in mode is replace, and DSH must keep
    appending to its own prompt for them, and for every launch with tools."""
    base = _run_launch(tmp_path)
    settings = replace(base.settings, system_prompt_mode=SystemPromptMode.REPLACE)
    launch = Launch(settings, base.library, role=role, access=access)
    assert not launch.no_tools
    assert launch.system_prompt_mode is SystemPromptMode.APPEND
    assert not can_replace_for(DSH, launch)


@pytest.mark.parametrize("role", [AgentType(name) for name in sorted(OPENED)], ids=lambda role: role.value)
def test_a_dsh_launch_without_tools_replaces(tmp_path, role):
    launch = _tool_less(tmp_path, role, Access.ADVISOR)
    assert can_replace_for(DSH, launch) and launch.system_prompt_mode is SystemPromptMode.REPLACE


def test_the_processor_launch_has_no_tool_either(tmp_path):
    assert can_replace_for(DSH, _tool_less(tmp_path, AgentType.PROCESSOR, None))


# --- The request audit ---------------------------------------------------------------------------------------


def _audited(tmp_path, *audits):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    rows = [{"type": "session", "sessionId": "s"}, *audits, STEP, {"type": "final", "text": "advice"},
            {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}}]
    return _result(launch, rows)


def test_a_tool_less_run_needs_exactly_its_one_audited_request(tmp_path):
    assert _audited(tmp_path, AUDIT)["is_error"] is False
    for audits in ((), (AUDIT, {**AUDIT, "seq": 2})):
        result = _audited(tmp_path, *audits)
        assert result["is_error"] is True and any("exactly one audited request" in e for e in result["errors"])


@pytest.mark.parametrize("audit", [
    {**AUDIT, "keys": [*AUDIT["keys"], "tools"]},
    {**AUDIT, "keys": [*AUDIT["keys"], "metadata"]},
    {**AUDIT, "seq": 2},
    {**AUDIT, "path": 7},
    {**AUDIT, "extra": True},
    {key: value for key, value in AUDIT.items() if key != "model"},
])
def test_an_audit_that_is_not_the_expected_record_fails_the_run(tmp_path, audit):
    result = _audited(tmp_path, audit)
    assert result["is_error"] is True and any("audit is not the expected one" in e for e in result["errors"])


def test_the_audit_record_is_only_read_in_a_tool_less_run(tmp_path):
    with_tools = _run_launch(tmp_path)
    stream = dsh.DshStream(model=with_tools.model, require_session=True)
    list(stream.translate(AUDIT))
    assert not stream._audits


@pytest.mark.parametrize("base, expected", [
    ("https://gateway.example/anthropic", "https://gateway.example/anthropic/v1/messages"),
    ("https://gateway.example/anthropic/", "https://gateway.example/anthropic/v1/messages"),
    ("https://gateway.example/anthropic/v1/", "https://gateway.example/anthropic/v1/messages"),
    ("http://127.0.0.1:8080", "http://127.0.0.1:8080/v1/messages"),
])
def test_the_one_url_a_tool_less_run_may_reach_is_the_messages_path_of_its_base_url(tmp_path, base, expected):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    provider = replace(launch.profile.resolved_model.endpoint, base_url=base)
    resolved = replace(launch.profile.resolved_model, endpoint=provider)
    profile = replace(launch.profile, resolved_model=resolved)
    assert dsh._messages_url(replace(launch, settings=replace(launch.settings, profile=profile))) == expected


def test_the_gate_is_in_the_tool_less_bootstrap_and_not_in_any_other(tmp_path):
    tool_less = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    text = dsh._bootstrap_files("/bin/sh", "Looper text", tool_less)["looper-bootstrap.mjs"]
    options = json.loads(text.split("await createBootstrap(")[1].rsplit(");", 1)[0])
    assert options["noTools"] is True and options["messagesUrl"].endswith("/v1/messages")
    assert options["model"] == "deepseek-flash" and options["requestKeys"] == list(dsh.NO_TOOLS_REQUEST_KEYS)
    worker = dsh._bootstrap_files("/bin/sh", "Looper text", _run_launch(tmp_path))["looper-bootstrap.mjs"]
    assert "messagesUrl" not in worker and "requestKeys" not in worker


# --- The environment -----------------------------------------------------------------------------------------


def test_a_tool_less_launch_drops_the_agent_socket_ssh_command_and_python_path(tmp_path, monkeypatch):
    inherited = {"PATH": "/usr/bin", "SSH_AUTH_SOCK": "/tmp/agent.sock", "GIT_SSH_COMMAND": "ssh -i key",
                 "PYTHONPATH": "/somewhere", "LANG": "C"}
    monkeypatch.setattr(child_env, "inherited", lambda: dict(inherited))
    names = {"SSH_AUTH_SOCK", "GIT_SSH_COMMAND", "PYTHONPATH"}
    assert names.isdisjoint(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR).environment())
    # The positive control: the same variables stay in any other launch's environment (the filter is the tool-less one).
    assert names <= set(dsh._launch_environment(_run_launch(tmp_path)))
    kept = dsh._launch_environment(_tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR))
    assert kept["PATH"] == "/usr/bin" and kept["LANG"] == "C"


# --- The spawn directory -------------------------------------------------------------------------------------


@pytest.fixture
def temporary(tmp_path, monkeypatch):
    root = tmp_path / "tmp"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(root))
    return root


@pytest.mark.parametrize("kind", list(spawn.SpawnKind))
def test_a_run_directory_is_closed_to_others_under_a_permissive_umask(temporary, kind):
    old = os.umask(0o002)
    try:
        directory = spawn._create_directory(kind, "abc123def456")
    finally:
        os.umask(old)
    assert directory.parent == temporary and directory.is_dir()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    # No directory of ours sits between the system's temporary directory and the run's.
    assert [path for path in temporary.iterdir()] == [directory]


def test_a_run_directory_another_user_created_first_is_never_used(temporary):
    taken = spawn._directory(spawn.SpawnKind.ADVISOR, "abc123def456")
    taken.mkdir(mode=0o777)
    with pytest.raises(FileExistsError):
        spawn._create_directory(spawn.SpawnKind.ADVISOR, "abc123def456")
    elsewhere = temporary.parent / "elsewhere"
    elsewhere.mkdir()
    taken.rmdir()
    taken.symlink_to(elsewhere)
    with pytest.raises(FileExistsError):
        spawn._create_directory(spawn.SpawnKind.ADVISOR, "abc123def456")
    assert list(elsewhere.iterdir()) == []


def test_a_directory_made_under_a_permissive_umask_passes_the_tool_less_workspace_check(temporary):
    old = os.umask(0o002)
    try:
        directory = spawn._create_directory(spawn.SpawnKind.ADVISOR, "abc123def456")
    finally:
        os.umask(old)
    assert dsh._private_workspace(directory) == directory.resolve()


# --- The stored runtime ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("version, expected", [(dsh.SUPPORTED_VERSION, True), ("0.2.1-rc.2", False), (None, False)])
def test_startup_gives_the_builtin_dsh_row_no_tools_only_when_it_was_probed_at_the_supported_version(
    monkeypatch, tmp_path, version, expected,
):
    from looper.agents.profile_registry import register_found_runtimes
    from tests.db_support import run_db

    async def test(pool):
        before = ["resume", "run"] if version != dsh.SUPPORTED_VERSION else ["mcp", "resident_session", "resume", "run"]
        await pool.execute("INSERT INTO agent_runtimes (id, name, type, version, capabilities, builtin) "
                           "VALUES ('rt-dsh', 'DSH', 'dsh', $1, $2, true)", version, before)
        await pool.execute("INSERT INTO agent_runtimes (id, name, type, version, capabilities) "
                           "VALUES ('rt-dsh-mine', 'mine', 'dsh', $1, $2)", dsh.SUPPORTED_VERSION, ["run"])
        monkeypatch.setenv("PATH", str(tmp_path))  # no dsh to find: only the stored rows are in play
        await register_found_runtimes()
        rows = {r["id"]: list(r["capabilities"]) for r in await pool.fetch(
            "SELECT id, capabilities FROM agent_runtimes WHERE type = 'dsh'")}
        assert rows["rt-dsh"] == (sorted(c.value for c in DSH.capabilities) if expected else sorted(before))
        assert rows["rt-dsh-mine"] == ["run"]  # an operator's own row is probed again, not rewritten

    run_db(test, monkeypatch)


# --- The cache split of a cost ---------------------------------------------------------------------------------


def _split_is_required(launch, result) -> bool:
    """The condition ``spawn.run_child`` fails a run on as over budget for an unknown cache-write split."""
    from looper.agents.run_usage import cache_split_known
    from looper.agents.runtimes import CostSource

    return launch.cost_source is CostSource.PROVIDER_PRICE and not launch.runtime.cache_writes_untimed \
        and not cache_split_known(result)


def test_only_dsh_is_exempt_from_the_cache_split_of_a_provider_priced_cost(tmp_path):
    """A run with cache writes and no split fails as over budget on a provider's price, as it always did, for
    Claude Code and every other runtime; DSH's usage has no split and one write price, so it is exact."""
    from tests.runtime_model_helpers import resolved_profile
    from looper.agents.profile_registry import RuntimeSpec
    from looper.agents.runtimes import ADAPTERS, CostSource

    wrote = {"modelUsage": {"glm-5.3": {"inputTokens": 10, "outputTokens": 5, "cacheCreationInputTokens": 7}}}
    claude = adapter("claude-code")
    profile = resolved_profile("cc", "Claude Code on a gateway", RuntimeSpec("cc", "Claude Code", "claude-code", "",
                               claude.capabilities), PROVIDER, "glm-5.3", "high")
    launch = Launch(AgentSettings(profile=profile), role=AgentType.ADVISOR, access=Access.ADVISOR)
    assert launch.cost_source is CostSource.PROVIDER_PRICE
    assert launch.price.model_price("glm-5.3").cache_write_1h_usd_per_mtok is None  # a price with one write price
    assert _split_is_required(launch, wrote)
    assert [name for name, found in ADAPTERS.items() if found.cache_writes_untimed] == ["dsh"]
    dsh_launch = _run_launch(tmp_path)
    assert dsh_launch.cost_source is CostSource.PROVIDER_PRICE and not _split_is_required(dsh_launch, wrote)
    assert dsh_launch.price.model_price("deepseek-flash").cost(
        dsh.Usage(input_tokens=10, output_tokens=5, cache_creation_tokens=7)) == pytest.approx(
        (10 * 0.30 + 5 * 1.20 + 7 * 0.30) / 1_000_000)


# --- A directory that cannot be created ------------------------------------------------------------------------


def test_a_run_directory_that_cannot_be_created_is_an_unavailable_run_not_an_exception(tmp_path, temporary):
    import asyncio

    child = spawn.ChildRun(spawn.SpawnKind.ADVISOR, SystemPrompt("p", {}), "turn", timeout_s=5,
                           role=AgentType.ADVISOR, run_id="abc123def456")
    spawn._directory(spawn.SpawnKind.ADVISOR, "abc123def456").mkdir()  # the name is taken
    launch = _run_launch(tmp_path)
    result = asyncio.run(spawn.run_child(child, parent=spawn.SpawnParent(None), settings=launch.settings,
                                         cap_usd=1.0, runtime_root=tmp_path / "runtime"))
    assert result.failure is spawn.ChildFailure.UNAVAILABLE and "working directory" in result.detail
    assert result.output is None and result.record_id is None


def test_a_tool_less_run_may_connect_to_its_endpoint_and_the_proxy_it_runs_behind(tmp_path, monkeypatch):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    monkeypatch.setattr(child_env, "inherited", lambda: {})
    assert dsh._connect_places(launch) == ["gateway.example:443"]
    monkeypatch.setattr(child_env, "inherited", lambda: {"HTTPS_PROXY": "http://proxy.internal:3128", "NO_PROXY": "x"})
    assert dsh._connect_places(launch) == ["gateway.example:443", "proxy.internal:3128"]


@pytest.mark.parametrize("base", ["https://[::1]:8443/anthropic", "http://[0:0:0:0:0:0:0:1]:80", "http://[2001:DB8::1]",
                                  "https://API.Example.COM", "http://127.0.0.1:9", "https://gateway.example:443/x/"])
def test_the_connection_gate_names_the_host_as_node_does(tmp_path, base):
    """The gate compares ``host:port`` with what Node passes to connect: its URL parser's host, an IPv6 address
    short and without brackets, a host in lower case, the scheme's port by default."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("GAP: node is required to name the host as Node does")
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    provider = replace(launch.profile.resolved_model.endpoint, base_url=base)
    profile = replace(launch.profile, resolved_model=replace(launch.profile.resolved_model, endpoint=provider))
    launch = replace(launch, settings=replace(launch.settings, profile=profile))
    known = subprocess.run([node, "-e", "const u = new URL(process.argv[1]); "
                            "console.log(u.hostname.replace(/^\\[|\\]$/g, '') + ':' + (u.port || (u.protocol === 'https:' ? 443 : 80)))",
                            base], capture_output=True, text=True, check=True).stdout.strip()
    assert dsh._connect_places(launch) == [known]


def test_an_address_with_a_zone_id_is_refused_at_launch(tmp_path):
    from looper.agents.runtimes import RuntimeUnsupported

    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    provider = replace(launch.profile.resolved_model.endpoint, base_url="http://[fe80::1%25en0]:80")
    profile = replace(launch.profile, resolved_model=replace(launch.profile.resolved_model, endpoint=provider))
    with pytest.raises(RuntimeUnsupported, match="zone id"):
        dsh._connect_places(replace(launch, settings=replace(launch.settings, profile=profile)))


def test_startup_without_dsh_installed_registers_nothing_for_it_and_changes_no_row(monkeypatch, tmp_path):
    """No dsh on PATH and no stored row: startup registers the runtimes it finds, adds no rt-dsh row and does not
    fail; an unsupported stored row keeps its empty capabilities."""
    from looper.agents.profile_registry import register_found_runtimes
    from tests.db_support import run_db

    async def test(pool):
        monkeypatch.setenv("PATH", str(tmp_path))
        assert "DSH" not in await register_found_runtimes()
        assert await pool.fetchval("SELECT count(*) FROM agent_runtimes WHERE type = 'dsh'") == 0
        await pool.execute("INSERT INTO agent_runtimes (id, name, type, version, capabilities, probe_error, builtin) "
                           "VALUES ('rt-dsh', 'DSH', 'dsh', '0.1.0', '{}', 'Unsupported DSH version', true)")
        await register_found_runtimes()
        row = await pool.fetchrow("SELECT version, capabilities, probe_error FROM agent_runtimes WHERE id = 'rt-dsh'")
        assert (row["version"], list(row["capabilities"]), row["probe_error"]) == ("0.1.0", [], "Unsupported DSH version")

    run_db(test, monkeypatch)


def test_startup_registration_does_not_need_a_dsh_adapter(monkeypatch):
    """A registry of adapters without DSH (a test's, or a build without it) is not an error."""
    import asyncio
    from unittest import mock

    from looper.agents import profile_registry
    from looper.db import profile_registry as db

    only = {name: found for name, found in profile_registry.runtimes.ADAPTERS.items() if name != "dsh"}
    monkeypatch.setattr(profile_registry.runtimes, "ADAPTERS", only)
    monkeypatch.setattr(db, "refresh_builtin_capabilities", mock.AsyncMock())
    monkeypatch.setattr(db, "get_runtime", mock.AsyncMock(side_effect=AssertionError("DSH row read")))
    monkeypatch.setattr(profile_registry, "_detected_runtime", mock.AsyncMock(return_value=None))
    assert asyncio.run(profile_registry.register_found_runtimes()) == []
