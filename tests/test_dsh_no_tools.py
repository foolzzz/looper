"""The DSH tool-less launch: what it guarantees, and that every other DSH launch is unchanged.

The tool-less configuration is a security boundary: these runs read content other people wrote, and the model's
only output may be text. Each test names the guarantee it proves: G1 no tool definition or side model call, G2 a tool call executes nothing,
G3 the model sees only Looper's text, G4 nothing is stored, G5 no other network, G6 failure is closed.
The advisor and its judge select this mode (tests/test_dsh_advisor_roles.py); the launches here are built directly.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import re
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

import pytest

from looper.agents.agent_settings import NO_HARNESS_ROLES, Access, AgentType, Launch
from looper import child_env
from looper.agents.library import EMPTY_LIBRARY, AgentLibrary
from looper.agents.runtimes import RuntimeUnsupported, dsh, dsh_runner
from tests.dsh_installed_stand_in import enabled_ids
from looper.agents.profile_registry import RuntimeSpec
from tests.runtime_model_helpers import resolved_profile
from tests.test_dsh_runtime import PROVIDER, _node, _run_launch
from tests.launch_test_support import launch_use_id

LOOPER_TEXT = 'Looper literal {{unknown}} / {{ secrets }} 中文 ${value}'
ROLES = [pytest.param(role, None if role is AgentType.PROCESSOR else Access.ADVISOR, id=role.value)
         for role in NO_HARNESS_ROLES]


def _installation(tmp_path: Path, version: str | None = dsh.SUPPORTED_VERSION, *,
                  dependencies: dict[str, str | None] | None = None) -> str:
    """A stand-in installation: an executable inside a package of the pinned version, with the two packages the
    tool-less configuration relies on (a dependency given as None is left out)."""
    root = tmp_path / "installation"
    (root / "bin").mkdir(parents=True, exist_ok=True)
    if version is not None:
        (root / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": version}))
    for name, wanted in {"dsh-base": dsh.SUPPORTED_VERSION, "dsh-headless": dsh.SUPPORTED_VERSION,
                         **(dependencies or {})}.items():
        package = root / "node_modules" / "@deepseek-ai" / name
        package.mkdir(parents=True, exist_ok=True)
        if wanted is not None:
            (package / "package.json").write_text(json.dumps({
                "name": f"@deepseek-ai/{name}", "version": wanted, "type": "module", "exports": "./runner.mjs"}))
    executable = root / "bin" / "dsh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    return str(executable)


def _tool_less(tmp_path: Path, role: AgentType, access: Access | None, *, bridge: bool = False,
               budget: float | None = None) -> Launch:
    base = _run_launch(tmp_path, budget=budget)
    library = replace(base.library, role=role.value) if bridge else EMPTY_LIBRARY
    launch = Launch(base.settings, library, role=role, access=access, use_id=launch_use_id(role))
    assert launch.no_tools
    return launch


def _prompt(tmp_path: Path, text: str = LOOPER_TEXT) -> Path:
    prompt = tmp_path / ".local" / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text(text)
    return prompt


def _command(tmp_path: Path, launch: Launch, *, cwd: Path | None = None, runtime=None, **kwargs) -> list[str]:
    cwd = cwd if cwd is not None else tmp_path / "cwd"
    cwd.mkdir(mode=0o700, exist_ok=True)
    runtime = runtime or dsh.DshRuntime()
    return runtime.run_command(_installation(tmp_path), cwd=cwd, prompt_file=_prompt(tmp_path), launch=launch,
                               **kwargs)


def _rows(command: list[str]) -> list[dict]:
    return json.loads(Path(command[command.index("--patch") + 1]).read_text())


def _disabled(rows: list[dict]) -> set[str]:
    return {row["id"] for row in rows if row.get("disabled") is True}


# G1: no tool definition and no side model call can be configured.

@pytest.mark.parametrize("role, access", ROLES)
def test_g1_patch_disables_every_tool_surface_for_every_tool_less_role(tmp_path, role, access):
    launch = _tool_less(tmp_path, role, access)
    rows = dsh._launch_patch(launch, tmp_path)
    required = {*dsh.NO_TOOLS_DISABLED, *dsh.NO_TOOLS_EPHEMERAL, "llm-retry"}
    assert required <= _disabled(rows)
    # A disabled plugin also carries no configuration that could be read as an enabled one.
    assert not [row for row in rows if row["id"] in required and "config" in row]
    for name in ("tool-bash", "bash-sandbox", "pwsh-sandbox", "tool-fs", "tool-web", "tool-subagent", "tool-skill",
                 "mcp-resources", "compaction-basic", "session-title"):
        assert name in _disabled(rows)
    system = [row for row in rows if row["id"] == "system-prompt"]
    assert system == [{"id": "system-prompt", "config": {
        "includeHarnessIdentity": False, "includeRuntimeContext": False, "personaPrefix": "", "personaSuffix": ""}}]


def test_g1_a_launch_that_only_lacks_an_mcp_bridge_still_gets_the_full_configuration(tmp_path):
    """The processor has no access level; removing only the bridge requirement must not yield tools."""
    launch = Launch(_run_launch(tmp_path).settings, EMPTY_LIBRARY, role=AgentType.PROCESSOR, use_id="processor.subscription")
    command = _command(tmp_path, launch)
    assert {*dsh.NO_TOOLS_DISABLED, *dsh.NO_TOOLS_EPHEMERAL} <= _disabled(_rows(command))


@pytest.mark.parametrize("role, access", ROLES)
def test_g1_a_bridge_library_yields_no_mcp(tmp_path, role, access):
    launch = _tool_less(tmp_path, role, access, bridge=True)
    assert launch.library.mcp_config
    assert not dsh._mcp(launch).servers and not dsh._mcp(launch).env
    files = dsh._bootstrap_files(_installation(tmp_path), LOOPER_TEXT, launch)["looper-bootstrap.mjs"]
    assert '"mcp": []' in files and '"noTools": true' in files and "test-run-token" not in files
    assert not any(name.startswith("LOOPER_DSH_MCP_SECRET_") for name in launch.environment())
    assert launch.runtime.launch_record(launch)["runtime_catalog"]["skipped"] == []


def test_g1_the_request_output_limit_follows_the_spend_cap(tmp_path):
    def limit(launch):
        rows = dsh._launch_patch(launch, tmp_path)
        return next(row for row in rows if row["id"] == "llm-deepseek")["config"]["models"][0].get("maxTokens")

    role = (AgentType.ADVISOR, Access.ADVISOR)
    assert limit(_tool_less(tmp_path, *role)) is None  # no cap: DSH's own default applies
    # deepseek-flash output costs 1.20 USD per million tokens: 0.012 USD buys 10,000 of them.
    assert limit(_tool_less(tmp_path, *role, budget=0.012)) == 10_000
    assert limit(_tool_less(tmp_path, *role, budget=0.0001)) == dsh.NO_TOOLS_MIN_OUTPUT_TOKENS
    assert limit(_tool_less(tmp_path, *role, budget=1000)) == dsh.DSH_MAX_OUTPUT_TOKENS


# G2: a tool call never runs.

def _result(launch: Launch, rows: list[dict], returncode: int = 0) -> dict:
    stream = dsh.DshStream(model=launch.model, require_session=True, no_tools=launch.no_tools,
                           root_only=dsh._root_only(launch))
    for row in rows:
        list(stream.translate(row))
    return stream._result(returncode)


# The record the bootstrap's request gate writes for the one request that passes it.
AUDIT = {"type": dsh.NO_TOOLS_AUDIT, "seq": 1, "path": "/v1/messages", "model": "deepseek-flash",
         "keys": ["max_tokens", "messages", "model", "stream", "system"]}
STEP = {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
        "usage": {"inputTokens": 5, "outputTokens": 2, "cacheReadTokens": 0, "cacheWriteTokens": 0}}


def test_g2_a_tool_call_in_a_tool_less_stream_fails_the_run(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    answered = [{"type": "session", "sessionId": "s"}, AUDIT, STEP, {"type": "final", "text": "advice"},
                {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}}]
    assert _result(launch, answered)["is_error"] is False  # positive control: the same stream without a tool call
    called = [answered[0], {"type": "tool_call", "callId": "c1", "tool": "bash", "input": {"command": "id"}},
              *answered[1:]]
    result = _result(launch, called)
    assert result["is_error"] is True and any("tool" in error for error in result["errors"])
    # The same events from a launch with tools are not an error: the check is the tool-less contract.
    worker = _run_launch(tmp_path)
    assert _result(worker, called)["is_error"] is False


# G3: the model sees Looper's text and nothing else.

@pytest.mark.parametrize("role, access", ROLES)
def test_g3_the_prompt_is_the_looper_text_with_no_runtime_notes_or_project_files(tmp_path, role, access):
    launch = _tool_less(tmp_path, role, access)
    (tmp_path / "AGENTS.md").write_text("PROJECT-INSTRUCTIONS-MARKER")
    assert dsh._prompt_text(LOOPER_TEXT, launch, cwd=tmp_path) == LOOPER_TEXT
    blocks = launch.runtime.prompt_blocks(launch, LOOPER_TEXT, cwd=tmp_path)
    assert [(block.owner, block.text) for block in blocks] == [("looper", LOOPER_TEXT)]
    assert "complete" in blocks[0].note
    command = _command(tmp_path, launch)
    bootstrap = Path(command[command.index("--patch") + 1]).with_name("looper-bootstrap.mjs").read_text()
    assert json.dumps(LOOPER_TEXT, ensure_ascii=False) in bootstrap
    assert "PROJECT-INSTRUCTIONS-MARKER" not in bootstrap and "Runtime notes" not in bootstrap


def test_g3_the_bootstrap_registers_the_text_as_the_only_system_section(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    executable = _installation(tmp_path)
    package = tmp_path / "installation" / "node_modules" / "@deepseek-ai" / "dsh-headless"
    (package / "runner.mjs").write_text('''
export const name = 'headless-runner';
export const Config = {};
export const inject = ['agents'];
export function apply(ctx, config) { ctx.started++; return 'delegated'; }
''')
    home = dsh.write_home(tmp_path / "local", dsh._bootstrap_files(executable, LOOPER_TEXT, launch))
    done = _node(tmp_path, '''
import assert from 'node:assert/strict';
globalThis[Symbol.for('looper.dsh.providerKey')] = 'DUMMY-DSH-KEY-bootstrap';
const plugin = await import(process.argv[2]);
assert.deepEqual(plugin.inject, ['agents', 'systemPrompt', 'tools']);
const guards = [], handlers = {}, sections = [];
const visible = [];
const ctx = {started: 0, reflect: {provide() {}}, tools: {guard: fn => guards.push(fn), getAll: () => visible}, on: (event, fn) => { handlers[event] = fn; },
             systemPrompt: {section: section => sections.push(section)}};
assert.equal(plugin.apply(ctx, {}), 'delegated');
assert.equal(ctx.started, 1);
assert.equal(sections.length, 1);
assert.equal(sections[0].complete, true);
assert.equal(sections[0].interpolate, false);
assert.equal(sections[0].text, JSON.parse(process.argv[3]));
// Every execution is refused, whatever its name; only the first model step may run.
for (const name of ['bash', 'read', 'mcp__looper__anything', '']) {
  assert.match(guards[0]({name}), /^LOOPER_NO_TOOLS:/);
}
let proceeded = 0;
const next = () => { proceeded++; return 'next'; };
assert.equal(await handlers['agent/pre-step']({step: 1}, next), 'next');
assert.deepEqual(await handlers['agent/pre-step']({step: 2}, next), {kind: 'reject'});
assert.equal(proceeded, 1);
// A registered tool, whatever its name, stops the run before its request.
visible.push({name: 'anything'});
assert.deepEqual(await handlers['agent/pre-step']({step: 1}, next), {kind: 'reject'});
assert.equal(proceeded, 1);
''', dsh.bootstrap_entry(home)["name"], json.dumps(LOOPER_TEXT))
    assert done.returncode == 0, done.stderr


def test_g3_g6_the_bootstrap_refuses_mcp_servers_in_a_tool_less_run(tmp_path):
    executable = _installation(tmp_path)
    package = tmp_path / "installation" / "node_modules" / "@deepseek-ai" / "dsh-headless"
    (package / "runner.mjs").write_text(
        "export const name = 'headless-runner', Config = {}, inject = [], apply = () => 0;")
    options = json.dumps({"executable": executable, "text": "x", "noTools": True,
                          "mcp": [{"serverName": "looper"}], "readOnly": False, "omissions": []})
    module = Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri()
    done = _node(tmp_path, f'''
import assert from 'node:assert/strict';
globalThis[Symbol.for('looper.dsh.providerKey')] = 'DUMMY-DSH-KEY-bootstrap';
const {{ createBootstrap }} = await import({json.dumps(module)});
await assert.rejects(createBootstrap({options}), /tool-less/);
''')
    assert done.returncode == 0, done.stderr


# G4: nothing about the run is stored where Looper does not remove it.

def test_g4_the_owner_home_is_inside_the_private_working_directory(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    cwd = tmp_path / "cwd"
    command = _command(tmp_path, launch, cwd=cwd)
    env = dict(item.split("=", 1) for item in command[1:command.index(_installation(tmp_path))])
    assert Path(env["DSH_HOME"]).parent == cwd.absolute() / ".dsh"
    assert Path(env["TMPDIR"]) == cwd.absolute() / ".dsh" / "home" / ".tmp" and Path(env["TMPDIR"]).is_dir()
    assert {*dsh.NO_TOOLS_EPHEMERAL} <= _disabled(_rows(command))
    # Preparing the same directory again is allowed; anything else in it is not.
    _command(tmp_path, launch, cwd=cwd)
    (cwd / "left-over.txt").write_text("x")
    with pytest.raises(RuntimeUnsupported, match="empty"):
        _command(tmp_path, launch, cwd=cwd)


def test_g4_a_tool_less_run_keeps_no_session_directory(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    with pytest.raises(RuntimeUnsupported, match="session"):
        _command(tmp_path, launch, session_dir=tmp_path / "kept")
    with pytest.raises(RuntimeUnsupported):
        dsh.DshRuntime().resident_command(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                                          launch=launch)
    consult = replace(launch, access=Access.CONSULT)
    assert not consult.no_tools
    with pytest.raises(RuntimeUnsupported):
        dsh.DshRuntime().consult_command(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                                         launch=launch, session_id="s", session_dir=tmp_path / "s",
                                         fork_dir=tmp_path / "f")


# G6: it fails closed.

@pytest.mark.parametrize("version", [None, "0.2.2-rc.4", "0.2.2"])
def test_g6_an_unsupported_or_unidentifiable_installation_is_refused_before_any_request(tmp_path, version):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    executable = _installation(tmp_path, version)
    with pytest.raises(RuntimeUnsupported, match="0.3.0-rc.4"):
        dsh.DshRuntime().run_command(executable, cwd=tmp_path / "cwd", prompt_file=_prompt(tmp_path), launch=launch)
    assert not (tmp_path / "cwd").exists()  # nothing was materialized for a launch that cannot be tool-less


def test_g6_the_same_installation_is_accepted_when_it_is_the_pinned_version(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    assert _command(tmp_path, launch)[-2:] == ["--json", "-"]


# The runner mode delegates a tool-less launch to this CLI path, and nothing else.

def _runner() -> dsh_runner.DshRunnerRuntime:
    return dsh_runner.DshRunnerRuntime(None, dsh=None)


@pytest.mark.parametrize("role, access", ROLES)
def test_runner_delegates_a_tool_less_launch_to_the_cli_path(tmp_path, role, access):
    launch = _tool_less(tmp_path, role, access)
    command = _command(tmp_path, launch, runtime=_runner())
    assert command[0] == "env" and command[-2:] == ["--json", "-"]
    assert {*dsh.NO_TOOLS_DISABLED} <= _disabled(_rows(command))
    cli = dsh.DshRuntime()
    cli_env = cli.environment(launch)
    runner_env = _runner().environment(launch)
    # Both tool-less paths omit the key. The child reads an inherited descriptor, not a file and not the environment.
    key = launch.profile.provider.api_key
    assert dsh.KEY_ENV not in runner_env and dsh.KEY_ENV not in cli_env
    assert runner_env == cli_env
    assert key not in json.dumps(cli_env)
    assert cli_env["NODE_OPTIONS"].startswith("--require ") and cli_env["NODE_OPTIONS"].endswith("dsh_key_fd.cjs")
    assert not any(part.startswith("LOOPER_DSH_KEY_FILE=") for part in command)
    assert key not in "\n".join(command)
    home = Path(next(part.split("=", 1)[1] for part in command if part.startswith("DSH_HOME=")))
    assert not (home / "provider-key").exists()
    assert _runner().prompt_blocks(launch, LOOPER_TEXT, cwd=tmp_path) == cli.prompt_blocks(
        launch, LOOPER_TEXT, cwd=tmp_path)
    assert _runner().launch_record(launch) == cli.launch_record(launch)


def test_runner_delegation_is_only_for_a_tool_less_launch(tmp_path):
    worker = _run_launch(tmp_path)
    with pytest.raises(RuntimeUnsupported, match="runner hosts"):
        _command(tmp_path, worker, runtime=_runner())
    tool_less_worker = Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.WORKER, access=Access.ADVISOR, use_id="worker")
    assert tool_less_worker.no_tools
    # A role the runner would host with tools never takes the hosted path when the launch is tool-less.
    with pytest.raises(RuntimeUnsupported):
        _runner().hosted_run(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                             launch=tool_less_worker, max_turns=1, timeout_s=1, session_dir=None, tools=None,
                             limits=None)
    planner = Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.PLANNER, access=Access.ADVISOR, use_id="planner")
    with pytest.raises(RuntimeUnsupported):
        _runner().resident_command(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                                   launch=planner)


# Spend: a tool-less run's root steps are its whole bill.

def test_a_tool_less_run_reports_complete_usage(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    record = launch.runtime.launch_record(launch)
    assert record["usage_complete"] is True and record["system_prompt_mode"] == "replace"
    assert record["web_search"] is False
    events = [{"type": "session", "sessionId": "s"}, AUDIT, STEP, {"type": "final", "text": "ok"},
              {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}}]
    assert _result(launch, events)["usage_complete"] is True
    assert _result(_run_launch(tmp_path), events)["usage_complete"] is False  # a Worker's is not

    async def parse():
        reader = asyncio.StreamReader()
        for row in events:
            reader.feed_data((json.dumps(row) + "\n").encode())
        reader.feed_eof()

        async def wait():
            return 0

        process = SimpleNamespace(stdout=reader, wait=wait)
        return [event async for event in launch.runtime.parse_process(process, model=launch.model, launch=launch)]

    done = asyncio.run(parse())[-1]
    assert done["usage_complete"] is True and done["is_error"] is False


# The settings and provider variables that choose the program or the code it loads are refused.

@pytest.mark.parametrize("name", ["PATH", "NODE_OPTIONS", "NODE_PATH", "NODE_EXTRA_CA_CERTS", "LD_PRELOAD",
                                  "DYLD_INSERT_LIBRARIES", "TMPDIR", "OPENSSL_CONF", "OPENSSL_MODULES",
                                  "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SOME_SETTING"])
def test_g6_a_settings_variable_that_selects_the_program_or_its_code_is_refused(tmp_path, name):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    other = tmp_path / "other"
    other.mkdir()
    refused = replace(launch, settings=replace(launch.settings, env=((name, str(other)),)))
    with pytest.raises(RuntimeUnsupported, match=name):
        _command(tmp_path, refused)
    with pytest.raises(RuntimeUnsupported, match=name):
        refused.environment()
    assert not (tmp_path / "cwd" / ".dsh").exists()
    harmless = replace(launch, settings=replace(launch.settings, env=(("LANG", "C"), ("TZ", "UTC"))))
    assert _command(tmp_path, harmless)[-2:] == ["--json", "-"]


def test_g6_a_provider_variable_that_selects_the_program_is_refused(tmp_path):
    base = _run_launch(tmp_path)
    provider = replace(PROVIDER, env=(("PATH", str(tmp_path)),))
    profile = resolved_profile("dsh-test", "DSH test", RuntimeSpec("dsh-test", "DSH", "dsh", "",
                               base.runtime.capabilities), provider, "deepseek-flash", "high")
    launch = Launch(replace(base.settings, profile=profile), EMPTY_LIBRARY, role=AgentType.ADVISOR,
                    access=Access.ADVISOR, use_id="advisor")
    assert dict(launch.profile.provider.env) == {"PATH": str(tmp_path)}
    with pytest.raises(RuntimeUnsupported, match="PATH"):
        _command(tmp_path, launch)


def test_g6_the_checked_executable_is_the_one_in_the_argv_and_the_bootstrap(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    real = Path(_installation(tmp_path))
    link = tmp_path / "linked-dsh"
    link.symlink_to(real)
    cwd = tmp_path / "cwd"
    cwd.mkdir(mode=0o700)
    command = dsh.DshRuntime().run_command(str(link), cwd=cwd, prompt_file=_prompt(tmp_path), launch=launch)
    program = next(item for item in command[1:] if "=" not in item)
    assert program == str(real.resolve()) and Path(program).is_absolute()
    bootstrap = Path(command[command.index("--patch") + 1]).with_name("looper-bootstrap.mjs")
    assert json.dumps(program) in bootstrap.read_text() or str(real.resolve()) in bootstrap.read_text()


@pytest.mark.parametrize("dependencies", [{"dsh-base": None}, {"dsh-headless": None},
                                          {"dsh-base": "0.2.2-rc.4"}, {"dsh-headless": "0.2.2"}])
def test_g6_the_packages_the_configuration_relies_on_must_be_the_pinned_version(tmp_path, dependencies):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    executable = _installation(tmp_path, dependencies=dependencies)
    with pytest.raises(RuntimeUnsupported, match="dsh-base and dsh-headless"):
        dsh.DshRuntime().run_command(executable, cwd=tmp_path / "cwd", prompt_file=_prompt(tmp_path), launch=launch)


@pytest.mark.parametrize("role", [role for role in NO_HARNESS_ROLES if role is not AgentType.PROCESSOR])
def test_g6_a_tool_less_role_never_gets_a_tool_bearing_launch(tmp_path, role):
    base = _run_launch(tmp_path)
    launch = Launch(base.settings, base.library, role=role, access=Access.FULL, use_id=launch_use_id(role))
    assert not launch.no_tools
    with pytest.raises(RuntimeUnsupported, match=role.value):
        dsh.DshRuntime().run_command(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                                     launch=launch)


# A system temporary directory is usually reached through a link; the run uses the real directory.

def test_g4_a_private_directory_reached_through_a_symlink_is_resolved_once(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    command = _command(tmp_path, launch, cwd=link)
    env = dict(item.split("=", 1) for item in command[1:command.index(_installation(tmp_path))])
    assert Path(env["DSH_HOME"]).parent == real.resolve() / ".dsh" and not Path(env["DSH_HOME"]).is_relative_to(link)
    assert next(row for row in _rows(command) if row["id"] == "sandbox-policy")["config"]["workspaceRoot"] == str(
        real.resolve())
    assert not (real / "link").exists() and (real / ".dsh").is_dir()


def test_g4_a_working_directory_others_can_enter_is_refused(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    with pytest.raises(RuntimeUnsupported, match="private"):
        dsh.DshRuntime().run_command(_installation(tmp_path), cwd=shared, prompt_file=_prompt(tmp_path),
                                     launch=launch)
    assert not (shared / ".dsh").exists()


# The directory chain of a private working directory: each ancestor is checked, not only the leaf.

UID, OTHER = 501, 502
S = 0o1000


def _chain(*levels):
    return [(Path(f"/level{index}"), owner, mode) for index, (owner, mode) in enumerate(levels)]


@pytest.mark.parametrize("levels, refused", [
    pytest.param([(0, 0o40755), (UID, 0o40700)], None, id="root parent, private leaf"),
    pytest.param([(0, 0o40755), (UID, 0o40777), (UID, 0o40700)], "can be changed", id="parent 0777 without sticky"),
    pytest.param([(0, 0o40755), (UID, 0o41777), (UID, 0o40700)], None, id="sticky parent, leaf is the user's"),
    pytest.param([(0, 0o41777), (UID, 0o40700)], None, id="system temporary directory"),
    pytest.param([(0, 0o41777), (OTHER, 0o40700), (UID, 0o40700)], "can be changed|belongs", id="below sticky: other's"),
    pytest.param([(0, 0o40755), (OTHER, 0o40755), (UID, 0o40700)], "belongs to another", id="middle level of another uid"),
    pytest.param([(0, 0o40755), (UID, 0o40775), (UID, 0o40700)], "can be changed", id="middle level group-writable"),
    pytest.param([(0, 0o40755), (UID, 0o40700)], None, id="private parent"),
    pytest.param([(0, 0o40755), (UID, 0o40755)], "not private", id="leaf readable by others"),
    pytest.param([(0, 0o40755), (OTHER, 0o40700)], "not private", id="leaf of another uid"),
])
def test_g4_the_whole_directory_chain_decides_whether_a_working_directory_is_private(levels, refused):
    reason = dsh._workspace_refusal(_chain(*levels), UID)
    if refused is None:
        assert reason is None
    else:
        assert reason is not None and re.search(refused, reason), reason


def test_g4_the_ancestors_below_a_sticky_directory_must_be_the_users():
    # A sticky parent protects only the entry directly below it: that entry must be the user's.
    chain = _chain((0, 0o41777), (OTHER, 0o40755), (UID, 0o40700))
    assert dsh._workspace_refusal(chain, UID)
    assert dsh._workspace_refusal(_chain((0, 0o41777), (UID, 0o40755), (UID, 0o40700)), UID) is None


def test_g4_a_writable_parent_refuses_a_real_directory_before_any_file_is_written(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    parent = tmp_path / "shared-parent"
    parent.mkdir()
    parent.chmod(0o777)
    cwd = parent / "private"
    cwd.mkdir(mode=0o700)
    with pytest.raises(RuntimeUnsupported, match="can be changed"):
        dsh.DshRuntime().run_command(_installation(tmp_path), cwd=cwd, prompt_file=_prompt(tmp_path), launch=launch)
    assert list(cwd.iterdir()) == []
    parent.chmod(0o1777)  # sticky and the leaf is ours: the system temporary directory's shape
    assert dsh.DshRuntime().run_command(_installation(tmp_path), cwd=cwd, prompt_file=_prompt(tmp_path),
                                        launch=launch)[-2:] == ["--json", "-"]


def test_g4_the_default_system_temporary_directory_is_accepted(tmp_path):
    import tempfile

    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    cwd = Path(tempfile.mkdtemp(prefix="looper-tool-less-"))  # created as the launch's caller does: private, 0700
    try:
        command = dsh.DshRuntime().run_command(_installation(tmp_path), cwd=cwd, prompt_file=_prompt(tmp_path),
                                               launch=launch)
        home = next(item.split("=", 1)[1] for item in command if item.startswith("DSH_HOME="))
        assert Path(home).parent == cwd.resolve() / ".dsh"
    finally:
        shutil.rmtree(cwd, ignore_errors=True)


# The accepted set of "disabled" values: only the boolean true disables a plugin; a platform-gated expression
# is an enabled plugin on the platforms where it is true.

def test_g1_a_disabled_value_other_than_true_counts_as_enabled():
    entries = [{"id": "off", "disabled": True}, {"id": "on"}, {"id": "gated", "disabled": "!!js process.platform === 'win32'"},
               {"id": "falsy", "disabled": False}, {"id": "text", "disabled": "true"}]
    assert enabled_ids(entries) == {"on", "gated", "falsy", "text"}


# Every other DSH launch is byte-identical to the previous release: the expected hashes were taken from main before
# this change, from the same function (``golden_actual``) run against that tree.

GOLDEN = {
    "worker": {
        "patch": "d7dc65538989fa909ccc10b5829f81a5f60d914eea791b1e934abae40d75ead5",
        "bootstrap": "9ea7a7c32ffe3b20af97bc5952350d3aa5ac63ba03ca9ef1d6737b3596bdf9d7",
        "argv": "ff833491225e9243d86c0850958380e461a51b72dec40e415a82ee013e1acad0",
        "env": "d06a348e70e7c6bc257635c8223a5d689361f6bdd3a93ff0ff64342c71fb32af",
        "record": "1e47386138cbc7f5d1fc742faddb13869705e0fd71b0b52a7d314c4ad6c6a567",
        "blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
        "runner_record": "c4a42847ff21416e27da34ec045fa33268d2f5c86251adab328ff5885412fc3a",
        "runner_blocks": "9515a54f8b279ff5cabb6220479ec651e69a4b738eaaec4ca2b07351dee18793",
    },
    "worker_without_bridge": {
        "patch": "d7dc65538989fa909ccc10b5829f81a5f60d914eea791b1e934abae40d75ead5",
        "bootstrap": "6b3cd272e9ed8dd68ddc691f1eb76f5370a8dabdfa835bf865988b1a7d620c39",
        "argv": "ff833491225e9243d86c0850958380e461a51b72dec40e415a82ee013e1acad0",
        "env": "90fd8803f6b7e633129b71a577a2d2ed4b057e1408939732308612828f11dc97",
        "record": "1e47386138cbc7f5d1fc742faddb13869705e0fd71b0b52a7d314c4ad6c6a567",
        "blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
        "runner_record": "c4a42847ff21416e27da34ec045fa33268d2f5c86251adab328ff5885412fc3a",
        "runner_blocks": "9515a54f8b279ff5cabb6220479ec651e69a4b738eaaec4ca2b07351dee18793",
    },
    "consult": {
        "patch": "83c40f4714d6d050278f3a199a21e4b1481b7fa3b456dc5e9aa8024c40869375",
        "bootstrap": "1fcc89ebefe9cc2b0b924c269e0bc6fb93712033513da9e90b7cca74298bfcc7",
        "argv": "ff833491225e9243d86c0850958380e461a51b72dec40e415a82ee013e1acad0",
        "env": "90fd8803f6b7e633129b71a577a2d2ed4b057e1408939732308612828f11dc97",
        "record": "c52bc2d745fca152cae5ab326750651efcdc188464977d4224f2939cd0b5b297",
        "blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
        "runner_record": "c4a42847ff21416e27da34ec045fa33268d2f5c86251adab328ff5885412fc3a",
        "runner_blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
    },
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def golden_actual(tmp_path: Path, name: str) -> dict[str, str]:
    base = tmp_path.resolve()
    cwd = base / "cwd"
    cwd.mkdir()
    executable = base / "dsh"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    worker = _run_launch(base)
    launch = {
        "worker": worker,
        "worker_without_bridge": Launch(worker.settings, AgentLibrary(role="worker"), role=AgentType.WORKER, use_id="worker"),
        "consult": Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.WORKER, access=Access.CONSULT, use_id="consult"),
    }[name]

    def normal(text: str) -> str:
        text = text.replace(str(base), "<TMP>").replace(sys.executable, "<PYTHON>")
        text = text.replace(Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri(), "<MODULE>")
        return re.sub(r"configs/[0-9a-f]{64}", "configs/<H>", text)

    def blocks(runtime):
        return _sha(json.dumps([list(dataclasses.astuple(block)) for block in
                                runtime.prompt_blocks(launch, "Looper {{literal}}", cwd=cwd)], ensure_ascii=False))

    prompt = base / ".local" / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_text("Looper {{literal}} 中文")
    runner = _runner()
    with mock.patch.object(child_env, "inherited", lambda: {"PATH": "/usr/bin"}):
        argv = launch.runtime.run_command(str(executable), cwd=cwd, prompt_file=prompt, launch=launch,
                                          session_dir=base / "owner")
        environment = launch.environment()
    bootstrap = dsh._bootstrap_files(str(executable), "Looper {{literal}} 中文", launch)["looper-bootstrap.mjs"]
    return {
        "patch": _sha(json.dumps(dsh._launch_patch(launch, "/work/cwd"), ensure_ascii=False)),
        "bootstrap": _sha(normal(bootstrap.replace(str(executable.resolve()), "<EXE>"))),
        "argv": _sha(normal(json.dumps(argv, ensure_ascii=False))),
        "env": _sha(normal(json.dumps(environment, sort_keys=True, ensure_ascii=False))),
        "record": _sha(json.dumps(launch.runtime.launch_record(launch), sort_keys=True)),
        "blocks": blocks(launch.runtime),
        "runner_record": _sha(json.dumps(runner.launch_record(launch), sort_keys=True)),
        "runner_blocks": blocks(runner),
    }


@pytest.mark.parametrize("name", ["worker", "worker_without_bridge", "consult"])
def test_existing_launches_are_byte_identical_to_the_previous_release(tmp_path, name):
    assert golden_actual(tmp_path, name) == GOLDEN[name]


def test_dsh_session_max_tokens_leaves_positive_compaction_budget(tmp_path):
    from looper.agents.failures import Evidence, FailureCause

    assert dsh.session_max_output_tokens(131_072) == 32_768
    assert dsh.session_max_output_tokens(655_360) == 163_840
    assert dsh.session_max_output_tokens(1_000_000) == dsh.DSH_MAX_OUTPUT_TOKENS
    assert dsh.session_max_output_tokens(1_048_576) == dsh.DSH_MAX_OUTPUT_TOKENS
    assert dsh.session_max_output_tokens(65_536) == 16_384
    assert dsh.session_max_output_tokens(None) == 32_000
    worker = _run_launch(tmp_path)
    patch = dsh._launch_patch(worker, tmp_path)
    model_entry = next(row for row in patch if row["id"] == "llm-deepseek")["config"]["models"][0]
    assert model_entry["maxTokens"] == dsh.session_max_output_tokens(worker.settings.resolved_model.model.context_window)

    runtime = dsh.DshRuntime()
    typed = runtime.failure_signal(
        {"is_error": True, "runner": {"error_kind": "CONTEXT_OVERFLOW"}, "errors": ["too big"]}, Evidence())
    assert typed is not None and typed.cause is FailureCause.CONTEXT
    text = runtime.failure_signal(
        {"is_error": True, "errors": ["request (661331 tokens) exceeds the available context size (655360 tokens)"]},
        Evidence())
    assert text is not None and text.cause is FailureCause.CONTEXT
    # Model output text in "result" must never trigger a context overflow classification.
    prose_only = runtime.failure_signal(
        {"is_error": True, "result": "prompt is too long and maximum context length", "errors": ["network error"]},
        Evidence())
    assert prose_only is None


def test_openai_chat_no_tools_patch_bootstrap_gate_and_audit(tmp_path):
    import shutil
    import subprocess
    from looper.agents.agent_settings import AgentSettings
    from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind
    from looper.agents.runtimes.pricing import model_price

    ark_provider = LegacyProviderSpec(
        "prov-ark", "ark-agent-plan", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_CHAT}), None,
        "http://127.0.0.1:18322/v1", (CatalogModel("deepseek-v4.1-flash-1214", context_window=1_048_576),),
        env=(("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "786432"),),
        api_key="sk-ark-toolless",
    )
    assert model_price(ark_provider, "deepseek-v4.1-flash-1214").complete
    profile = resolved_profile(
        "dsh-ark-advisor", "dsh/deepseek-ark",
        RuntimeSpec("rt-dsh", "DSH", "dsh", _installation(tmp_path), dsh.DshRuntime().capabilities),
        ark_provider, "deepseek-v4.1-flash-1214",
    )
    launch = Launch(
        AgentSettings(profile=profile, max_budget_usd=0.012), EMPTY_LIBRARY,
        role=AgentType.ADVISOR, access=Access.ADVISOR, use_id="advisor",
    )
    # Foreign Claude-Code-only preset env vars are ignored (not refused and not injected) by DSH no_tools.
    child = launch.environment()
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in child
    rows = dsh._launch_patch(launch, tmp_path)
    disabled = {row["id"] for row in rows if row.get("disabled") is True}
    assert "llm-deepseek" in disabled and "llm-pi-ai" not in disabled
    pi_row = next(row for row in rows if row["id"] == "llm-pi-ai" and "config" in row)
    model_cfg = pi_row["config"]["providers"][dsh.OPENAI_PROVIDER_ID]["models"][0]
    assert model_cfg["id"] == "deepseek-v4.1-flash-1214"
    assert model_cfg["maxTokens"] == 10_000  # 0.012 / 1.20 * 1_000_000

    assert dsh._messages_url(launch) == "http://127.0.0.1:18322/v1/chat/completions"
    bootstrap_js = dsh._bootstrap_files(_installation(tmp_path), LOOPER_TEXT, launch)["looper-bootstrap.mjs"]
    assert '"protocol": "openai-chat"' in bootstrap_js
    assert '"messagesUrl": "http://127.0.0.1:18322/v1/chat/completions"' in bootstrap_js
    assert '"max_completion_tokens"' in bootstrap_js

    # DshStream accepts OpenAI Chat request audit + usage without cacheWriteTokens.
    stream = dsh.DshStream(
        model=launch.model, require_session=True, no_tools=True, root_only=True,
        protocol=ApiProtocol.OPENAI_CHAT,
    )
    for event in [
        {"type": "session", "sessionId": "s-ark"},
        {"type": dsh.NO_TOOLS_AUDIT, "seq": 1, "path": "/v1/chat/completions",
         "model": "deepseek-v4.1-flash-1214",
         "keys": ["max_completion_tokens", "messages", "model", "reasoning_effort", "store", "stream", "stream_options"]},
        {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
         "usage": {"inputTokens": 40, "outputTokens": 12, "totalTokens": 52}},
        {"type": "final", "text": "ok"},
        {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
    ]:
        list(stream.translate(event))
    result = stream._result(0)
    assert result["is_error"] is False and result["usage_complete"] is True

    # Real Node check of dsh_bootstrap.mjs openai-chat gatedFetch (accepts valid, rejects tools / over-cap / 2nd req).
    node_script = f"""
import {{ createBootstrap }} from {json.dumps(Path(dsh.__file__).with_name('dsh_bootstrap.mjs').resolve().as_uri())};
globalThis[Symbol.for('looper.dsh.providerKey')] = 'sk-ark-toolless';
globalThis.fetch = async () => ({{ ok: true, status: 200 }});
const fakeExe = {json.dumps(str(Path(shutil.which('dsh') or _installation(tmp_path))))};
await createBootstrap({{
  executable: fakeExe,
  text: 'System text',
  noTools: true,
  protocol: 'openai-chat',
  messagesUrl: 'http://127.0.0.1:18322/v1/chat/completions',
  model: 'deepseek-v4.1-flash-1214',
  requestKeys: {json.dumps(list(dsh.NO_TOOLS_OPENAI_REQUEST_KEYS))},
  connect: ['127.0.0.1:18322'],
  maxTokens: 10000,
}});
const checkErr = async (fn, substr) => {{
  try {{ await fn(); throw new Error('expected throw'); }}
  catch (e) {{ if (!String(e.message).includes(substr)) throw new Error(`unexpected: ${{e.message}}`); }}
}};
await checkErr(() => globalThis.fetch('http://127.0.0.1:18322/v1/chat/completions', {{
  body: JSON.stringify({{ model: 'deepseek-v4.1-flash-1214', messages: [{{ role: 'user', content: 'hi' }}], tools: [] }})
}}), 'outside the allowed set');
await checkErr(() => globalThis.fetch('http://127.0.0.1:18322/v1/chat/completions', {{
  body: JSON.stringify({{ model: 'deepseek-v4.1-flash-1214', messages: [{{ role: 'user', content: 'hi' }}], max_completion_tokens: 99999 }})
}}), 'more output');
await globalThis.fetch('http://127.0.0.1:18322/v1/chat/completions', {{
  body: JSON.stringify({{
    model: 'deepseek-v4.1-flash-1214',
    messages: [{{ role: 'system', content: 'sys' }}, {{ role: 'user', content: [{{ type: 'text', text: 'hi' }}] }}],
    max_completion_tokens: 2048,
    stream: true,
    stream_options: {{ include_usage: true }},
    store: false,
    reasoning_effort: 'high',
  }})
}});
await checkErr(() => globalThis.fetch('http://127.0.0.1:18322/v1/chat/completions', {{
  body: JSON.stringify({{ model: 'deepseek-v4.1-flash-1214', messages: [{{ role: 'user', content: 'hi' }}], max_completion_tokens: 100 }})
}}), 'second request');
"""
    if shutil.which("dsh") and shutil.which("node"):
        done = subprocess.run(["node", "--input-type=module", "-e", node_script], capture_output=True, text=True, timeout=15)
        assert done.returncode == 0, done.stderr
        assert '"type":"looper_request_audit"' in done.stdout and '"/v1/chat/completions"' in done.stdout
