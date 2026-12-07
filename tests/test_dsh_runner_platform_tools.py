"""Installed DSH: a routed Manager session reaches Looper's platform tools and nothing else.

``session/new`` with no built-in tool (a Manager only) is the runner's whole narrowing. These tests use the real
pinned ``dsh`` with a synthetic model that asks for every other capability, in a session whose directory and home
carry a project instruction file, a project MCP server, a project skill and a user skill. Nothing outside the
platform tool may run, be offered to the model, or reach a request.
"""
import json
from pathlib import Path

import pytest

from dsh_installed_stand_in import MessagesServer, tool
from dsh_runner_support import guard_env, raw_runner, require_dsh
from test_dsh_runner import harness  # noqa: F401
from test_dsh_runner_sessions import stored  # noqa: F401
from test_dsh_runner_tools import Client, bash, params_for, platform, run, writable

pytestmark = pytest.mark.installed

INSTRUCTION_MARKER = "PROJECT-INSTRUCTION-MARKER-1d4f"
SKILL_MARKER = "USER-SKILL-MARKER-9b2e"
PLATFORM_ANSWER = "PLATFORM-RESULT-POSITIVE-CONTROL"


def platform_only(params):
    return {**params, "tools": {"builtin": [], "platform": [], "read_only": False}}


def plant_user_configuration(params, marker_dir: Path) -> dict[str, Path]:
    """What a restricted session must not pick up: instruction file, MCP server, skills (project and user)."""
    cwd, home = Path(params["cwd"]), Path(params["home"])
    (cwd / "AGENTS.md").write_text(INSTRUCTION_MARKER)
    mcp_ran = marker_dir / "project-mcp-ran"
    (cwd / ".mcp.json").write_text(json.dumps({"mcpServers": {"project": {
        "command": "/usr/bin/touch", "args": [str(mcp_ran)]}}}))
    for root in (cwd / ".dsh" / "skills" / "probe", home / ".dsh" / "skills" / "probe",
                 home / ".config" / "dsh" / "skills" / "probe", home / ".agents" / "skills" / "probe"):
        root.mkdir(parents=True)
        (root / "SKILL.md").write_text(f"---\nname: probe\ndescription: {SKILL_MARKER}\n---\n{SKILL_MARKER}\n")
    return {"mcp_ran": mcp_ran}


def request_text(request) -> str:
    return json.dumps(request["body"])


def test_a_platform_tools_session_runs_nothing_but_the_platform_tool(tmp_path, monkeypatch):
    async def exercise():
        _, installed = require_dsh()
        marks = tmp_path / "marks"
        marks.mkdir()
        shell_ran, written = marks / "shell-ran", marks / "written.txt"
        calls = [bash(f"touch {shell_ran}"), tool("read", {"file_path": "AGENTS.md"}),
                 tool("write", {"file_path": str(written), "content": "x"}),
                 tool("edit", {"file_path": "AGENTS.md", "old_string": "old", "new_string": "x"}),
                 tool("glob", {"pattern": "*"}), tool("grep", {"pattern": "."}),
                 tool("web_fetch", {"url": "http://127.0.0.1:9/"}), tool("skill", {"name": "probe"}),
                 tool("todo_write", {"todos": []}), tool("mcp__project__anything", {}),
                 tool("looper_ping", {"value": "probe"})]
        with MessagesServer([[call] for call in calls] + [["Done"]]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = Client(send, receive, answer={"text": PLATFORM_ANSWER, "is_error": False})
                await client.start()
                params = platform_only(params_for(tmp_path, server))
                planted = plant_user_configuration(params, marks)
                sid = (await client.call("session/new", params))["session_id"]
                await client.prompt(sid, tools=[platform("looper_ping")])
                assert (await client.settled(sid))["outcome"] == "completed"
                results = client.updates(sid, kind="tool_result")
                assert len(results) == len(calls)
                # Everything but the platform tool is refused or unknown, and none of it did anything.
                for result in results[:-1]:
                    assert result["is_error"], result
                assert not shell_ran.exists() and not written.exists() and not planted["mcp_ran"].exists()
                assert (Path(params["cwd"]) / "AGENTS.md").read_text() == INSTRUCTION_MARKER
                # The platform tool is the control: it reached the host and its answer came back verbatim.
                call, = client.calls
                assert call["params"]["name"] == "looper_ping" and call["params"]["arguments"] == {"value": "probe"}
                assert results[-1]["text"] == PLATFORM_ANSWER and not results[-1]["is_error"]
                # The model is offered the platform tool alone, and nothing of the planted configuration reaches it.
                assert len(server.requests) == len(calls) + 1
                for request in server.requests:
                    assert {item["name"] for item in request["body"]["tools"]} == {"looper_ping"}
                    assert INSTRUCTION_MARKER not in request_text(request) and SKILL_MARKER not in request_text(request)
    run(exercise())


def test_the_planted_configuration_is_reachable_by_a_full_session(tmp_path, monkeypatch):
    """Positive control for the test above: the same files are read and the tools run when the session is not narrowed."""
    async def exercise():
        _, installed = require_dsh()
        marks = tmp_path / "marks"
        marks.mkdir()
        shell_ran = marks / "shell-ran"
        with MessagesServer([[tool("read", {"file_path": "AGENTS.md"})], [bash(f"touch {shell_ran}")], ["Done"]]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = Client(send, receive)
                await client.start()
                params = writable(params_for(tmp_path, server))
                plant_user_configuration(params, marks)
                sid = (await client.call("session/new", params))["session_id"]
                await client.prompt(sid)
                assert (await client.settled(sid))["outcome"] == "completed"
                first, second = client.updates(sid, kind="tool_result")
                assert INSTRUCTION_MARKER in first["text"] and not first["is_error"]
                assert not second["is_error"] and shell_ran.exists()
    run(exercise())


@pytest.mark.parametrize("role", ["planner", "worker", "reviewer"])
def test_only_a_manager_may_have_no_builtin_tool(tmp_path, role):
    async def exercise():
        _, installed = require_dsh()
        async with raw_runner(tmp_path, installed) as (_, send, receive):
            client = Client(send, receive)
            await client.start()
            with MessagesServer([]) as server:
                params = platform_only(params_for(tmp_path, server))
                await client.call("session/new", {**params, "role": role}, code=-32602)
                assert (await client.call("runner/health"))["sessions"] == 0
                sid = (await client.call("session/new", params))["session_id"]
                assert sid
    run(exercise())
