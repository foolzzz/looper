"""The DSH tool-less launch: what it guarantees, and that every other DSH launch is unchanged.

The tool-less configuration is a security boundary: these runs read content other people wrote, and the model's
only output may be text. Each test names the guarantee it proves: G1 no tool definition or side model call, G2 a tool call executes nothing,
G3 the model sees only Looper's text, G4 nothing is stored, G5 no other network, G6 failure is closed.
No role selects this mode yet; the launches here are built directly.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from looper.agents.agent_settings import NO_HARNESS_ROLES, Access, AgentType, Launch
from looper.agents.library import EMPTY_LIBRARY
from looper.agents.runtimes import RuntimeUnsupported, dsh, dsh_runner
from tests.test_dsh_runtime import _node, _run_launch

LOOPER_TEXT = 'Looper literal {{unknown}} / {{ secrets }} 中文 ${value}'
ROLES = [pytest.param(role, None if role is AgentType.PROCESSOR else Access.ADVISOR, id=role.value)
         for role in NO_HARNESS_ROLES]


def _installation(tmp_path: Path, version: str | None = dsh.SUPPORTED_VERSION) -> str:
    """A stand-in installation: an executable inside a package of the pinned version."""
    root = tmp_path / "installation"
    (root / "bin").mkdir(parents=True, exist_ok=True)
    if version is not None:
        (root / "package.json").write_text(json.dumps({"name": "@deepseek-ai/dsh", "version": version}))
    executable = root / "bin" / "dsh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    return str(executable)


def _tool_less(tmp_path: Path, role: AgentType, access: Access | None, *, bridge: bool = False,
               budget: float | None = None) -> Launch:
    base = _run_launch(tmp_path, budget=budget)
    library = replace(base.library, role=role.value) if bridge else EMPTY_LIBRARY
    launch = Launch(base.settings, library, role=role, access=access)
    assert launch.no_tools
    return launch


def _prompt(tmp_path: Path, text: str = LOOPER_TEXT) -> Path:
    prompt = tmp_path / ".local" / "prompts" / "system.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text(text)
    return prompt


def _command(tmp_path: Path, launch: Launch, *, cwd: Path | None = None, runtime=None, **kwargs) -> list[str]:
    cwd = cwd if cwd is not None else tmp_path / "cwd"
    cwd.mkdir(exist_ok=True)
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
    for name in ("tool-bash", "tool-fs", "tool-web", "tool-subagent", "tool-skill", "mcp-resources",
                 "compaction-basic", "session-title"):
        assert name in _disabled(rows)
    system = [row for row in rows if row["id"] == "system-prompt"]
    assert system == [{"id": "system-prompt", "config": {
        "includeHarnessIdentity": False, "includeRuntimeContext": False, "personaPrefix": "", "personaSuffix": ""}}]


def test_g1_a_launch_that_only_lacks_an_mcp_bridge_still_gets_the_full_configuration(tmp_path):
    """The processor has no access level; removing only the bridge requirement must not yield tools."""
    launch = Launch(_run_launch(tmp_path).settings, EMPTY_LIBRARY, role=AgentType.PROCESSOR)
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


STEP = {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
        "usage": {"inputTokens": 5, "outputTokens": 2, "cacheReadTokens": 0, "cacheWriteTokens": 0}}


def test_g2_a_tool_call_in_a_tool_less_stream_fails_the_run(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    answered = [{"type": "session", "sessionId": "s"}, STEP, {"type": "final", "text": "advice"},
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
    package = tmp_path / "installation" / "node_modules" / "@deepseek-ai" / "dsh-headless"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"type": "module", "exports": "./runner.mjs"}))
    (package / "runner.mjs").write_text('''
export const name = 'headless-runner';
export const Config = {};
export const inject = ['agents'];
export function apply(ctx, config) { ctx.started++; return 'delegated'; }
''')
    executable = _installation(tmp_path)
    home = dsh.write_home(tmp_path / "local", dsh._bootstrap_files(executable, LOOPER_TEXT, launch))
    done = _node(tmp_path, '''
import assert from 'node:assert/strict';
const plugin = await import(process.argv[2]);
assert.deepEqual(plugin.inject, ['agents', 'systemPrompt', 'tools']);
const guards = [], handlers = {}, sections = [];
const ctx = {started: 0, tools: {guard: fn => guards.push(fn)}, on: (event, fn) => { handlers[event] = fn; },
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
''', dsh.bootstrap_entry(home)["name"], json.dumps(LOOPER_TEXT))
    assert done.returncode == 0, done.stderr


def test_g3_g6_the_bootstrap_refuses_mcp_servers_in_a_tool_less_run(tmp_path):
    executable = _installation(tmp_path)
    package = tmp_path / "installation" / "node_modules" / "@deepseek-ai" / "dsh-headless"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"type": "module", "exports": "./runner.mjs"}))
    (package / "runner.mjs").write_text(
        "export const name = 'headless-runner', Config = {}, inject = [], apply = () => 0;")
    options = json.dumps({"executable": executable, "text": "x", "noTools": True,
                          "mcp": [{"serverName": "looper"}], "readOnly": False, "omissions": []})
    module = Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri()
    done = _node(tmp_path, f'''
import assert from 'node:assert/strict';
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
    with pytest.raises(RuntimeUnsupported, match="0.2.2-rc.5"):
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
    assert _runner().environment(launch) == cli.environment(launch)
    assert _runner().prompt_blocks(launch, LOOPER_TEXT, cwd=tmp_path) == cli.prompt_blocks(
        launch, LOOPER_TEXT, cwd=tmp_path)
    assert _runner().launch_record(launch) == cli.launch_record(launch)


def test_runner_delegation_is_only_for_a_tool_less_launch(tmp_path):
    worker = _run_launch(tmp_path)
    with pytest.raises(RuntimeUnsupported, match="runner hosts"):
        _command(tmp_path, worker, runtime=_runner())
    tool_less_worker = Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.WORKER, access=Access.ADVISOR)
    assert tool_less_worker.no_tools
    # A role the runner would host with tools never takes the hosted path when the launch is tool-less.
    with pytest.raises(RuntimeUnsupported):
        _runner().hosted_run(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                             launch=tool_less_worker, max_turns=1, timeout_s=1, session_dir=None, tools=None,
                             limits=None)
    planner = Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.PLANNER, access=Access.ADVISOR)
    with pytest.raises(RuntimeUnsupported):
        _runner().resident_command(_installation(tmp_path), cwd=tmp_path, prompt_file=_prompt(tmp_path),
                                   launch=planner)


# Spend: a tool-less run's root steps are its whole bill.

def test_a_tool_less_run_reports_complete_usage(tmp_path):
    launch = _tool_less(tmp_path, AgentType.ADVISOR, Access.ADVISOR)
    record = launch.runtime.launch_record(launch)
    assert record["usage_complete"] is True and record["system_prompt_mode"] == "replace"
    assert record["web_search"] is False
    events = [{"type": "session", "sessionId": "s"}, STEP, {"type": "final", "text": "ok"},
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


# Every other DSH launch is byte-identical to origin/main: the hashes were taken from it before this change.

GOLDEN = {
    "worker": {
        "patch": "013b70a2eab350c70bb1cd0428d7d1b830fe510fa7fa4c04544015902f1d99bf",
        "bootstrap": "9ea7a7c32ffe3b20af97bc5952350d3aa5ac63ba03ca9ef1d6737b3596bdf9d7",
        "record": "1e47386138cbc7f5d1fc742faddb13869705e0fd71b0b52a7d314c4ad6c6a567",
        "blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
        "runner_record": "c4a42847ff21416e27da34ec045fa33268d2f5c86251adab328ff5885412fc3a",
        "runner_blocks": "9515a54f8b279ff5cabb6220479ec651e69a4b738eaaec4ca2b07351dee18793",
    },
    "consult": {
        "patch": "421685770eb211cf1d2b229fc43fc36d114f53d8871d177a93c1f508ad97de44",
        "bootstrap": "1fcc89ebefe9cc2b0b924c269e0bc6fb93712033513da9e90b7cca74298bfcc7",
        "record": "c52bc2d745fca152cae5ab326750651efcdc188464977d4224f2939cd0b5b297",
        "blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
        "runner_record": "c4a42847ff21416e27da34ec045fa33268d2f5c86251adab328ff5885412fc3a",
        "runner_blocks": "e9803cfa5800c9b7b87a410c34aff7c743c6c57b3322d27d18c2dbed85860322",
    },
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("name", ["worker", "consult"])
def test_existing_launches_are_byte_identical_to_the_previous_release(tmp_path, name):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    executable = tmp_path / "dsh"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    worker = _run_launch(tmp_path)
    launch = worker if name == "worker" else Launch(worker.settings, EMPTY_LIBRARY, role=AgentType.WORKER,
                                                    access=Access.CONSULT)
    assert not launch.no_tools
    bootstrap = dsh._bootstrap_files(str(executable), "Looper {{literal}} 中文", launch)["looper-bootstrap.mjs"]
    bootstrap = (bootstrap.replace(str(executable.resolve()), "<EXE>").replace(sys.executable, "<PYTHON>")
                 .replace(Path(dsh.__file__).with_name("dsh_bootstrap.mjs").resolve().as_uri(), "<MODULE>"))
    runner = _runner()

    def blocks(runtime):
        return _sha(json.dumps([list(dataclasses.astuple(block)) for block in
                                runtime.prompt_blocks(launch, "Looper {{literal}}", cwd=cwd)], ensure_ascii=False))

    actual = {
        "patch": _sha(json.dumps(dsh._launch_patch(launch, "/work/cwd"), ensure_ascii=False)),
        "bootstrap": _sha(bootstrap),
        "record": _sha(json.dumps(launch.runtime.launch_record(launch), sort_keys=True)),
        "blocks": blocks(launch.runtime),
        "runner_record": _sha(json.dumps(runner.launch_record(launch), sort_keys=True)),
        "runner_blocks": blocks(runner),
    }
    assert actual == GOLDEN[name]
