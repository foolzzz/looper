"""The task Manager role on the installed DSH runner: roots, tools, no MCP, task-bound tools only.

Each test names the boundary it pins; the mutation list is in the pull request.
"""
import os
from pathlib import Path

import pytest

from dsh_installed_stand_in import MessagesServer, tool
from dsh_runner_support import guard_env, raw_runner, require_dsh
from test_dsh_runner_tools import Client, bash, params_for, platform, run

pytestmark = pytest.mark.installed
TASK_TOOLS = ["task_status", "task_requirement_set"]
DIRECT = ["read", "glob", "grep", "write", "edit", "bash"]
ORCHESTRATED = ["read", "glob", "grep"]


def task_manager(tmp_path, server, *, direct, links=(), **overrides):
    params = params_for(tmp_path, server)
    params.update(role="task_manager", add_dirs=[str(link) for link in links],
                  tools={"builtin": DIRECT if direct else ORCHESTRATED, "platform": [], "read_only": not direct})
    if direct:
        params["shell_confinement"] = {"mode": "off"}
    params.update(overrides)
    return params


async def session(tmp_path, server, send, receive):
    client = Client(send, receive)
    await client.start()
    return client


@pytest.mark.parametrize("direct", [True, False], ids=["direct", "orchestrated"])
def test_startup_report_names_the_roots_and_tools_the_guard_enforces(tmp_path, direct):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = await session(tmp_path, server, send, receive)
                real = tmp_path / "real-link"
                real.mkdir()
                alias = tmp_path / "alias-link"
                alias.symlink_to(real, target_is_directory=True)
                params = task_manager(tmp_path, server, direct=direct, links=[alias])
                created = await client.call("session/new", params)
                expected = {"tools": sorted(DIRECT if direct else ORCHESTRATED),
                            "roots": [os.path.realpath(params["cwd"]), os.path.realpath(real)]}
                if direct:
                    expected["confinement"] = {"mode": "off", "mechanism": None}
                assert created["report"] == expected
                await client.call("session/close", {"session_id": created["session_id"]})
                loaded = await client.call("session/load", {**params, "session_id": created["session_id"]})
                assert loaded["report"] == created["report"]
    run(exercise())


def test_every_role_reports_and_the_prompt_ack_names_the_admitted_tools(tmp_path):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([["Done"]]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = await session(tmp_path, server, send, receive)
                params = params_for(tmp_path, server)
                created = await client.call("session/new", params)
                assert created["report"]["tools"] == ["glob", "grep", "read"]
                assert created["report"]["roots"] == [os.path.realpath(params["cwd"])]
                sid = created["session_id"]
                ack = await client.prompt(sid, tools=[platform("looper_a")])
                assert ack["tools"] == ["glob", "grep", "looper_a", "read"]
                assert (await client.settled(sid))["outcome"] == "completed"
    run(exercise())


@pytest.mark.parametrize("mcp", ["mcp_servers", "mcp"])
@pytest.mark.parametrize("role", ["task_manager", "manager"])
def test_no_session_accepts_an_mcp_server_config(tmp_path, role, mcp):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = await session(tmp_path, server, send, receive)
                params = task_manager(tmp_path, server, direct=False, role=role)
                for value in ({}, {"x": {"command": "true"}}, [], None):
                    await client.call("session/new", {**params, mcp: value}, code=-32602)
                assert (await client.call("runner/health"))["sessions"] == 0
                await client.call("session/new", params)  # positive control: the same params without the key
                assert (await client.call("runner/health"))["sessions"] == 1
    run(exercise())


@pytest.mark.parametrize("change,code", [
    ({"role": "task_managers"}, -32602), ({"role": "Task_Manager"}, -32602), ({"role": ""}, -32602),
    ({"tools": {"builtin": [], "platform": [], "read_only": True}}, -32602),
    ({"tools": {"builtin": ["glob", "grep"], "platform": [], "read_only": True}}, -32602),
    ({"tools": {"builtin": ["read", "web_fetch"], "platform": [], "read_only": True}}, -32602),
    ({"tools": {"builtin": ["read", "bash"], "platform": [], "read_only": True}}, -32008),
    ({"tools": {"builtin": ["read", "write"], "platform": [], "read_only": True}}, -32008),
    ({"tools": {"builtin": ["read"], "platform": [platform("task_status")], "read_only": True}}, -32007),
    ({"fork_from": {"session_id": "source"}}, -32008),
], ids=["role-typo", "role-case", "role-empty", "no-builtin", "no-read", "unknown-builtin",
        "read-only-bash", "read-only-write", "platform-at-start", "fork"])
def test_the_runner_refuses_what_the_contract_forbids_for_the_task_manager(tmp_path, change, code):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = await session(tmp_path, server, send, receive)
                await client.call("session/new", {**task_manager(tmp_path, server, direct=False), **change}, code=code)
                assert (await client.call("runner/health"))["sessions"] == 0
    run(exercise())


def test_only_the_task_bound_tools_are_registered_for_the_task_manager(tmp_path):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([[tool("task_status", {})], ["Done"]]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = Client(send, receive, answer={"text": "STATUS", "is_error": False})
                await client.start()
                sid = (await client.call("session/new", task_manager(tmp_path, server, direct=True)))["session_id"]
                for names in (["looper_other"], ["task_status", "looper_other"], ["task_status_extra"],
                              ["task_requirement_set", "memory_write"]):
                    await client.call("session/prompt", {"session_id": sid, "trace_id": "bad", "text": "x",
                        "tools": [platform(name) for name in names]}, code=-32602)
                assert not client.updates(sid, "bad") and not client.calls
                ack = await client.prompt(sid, "ok", tools=[platform(name) for name in TASK_TOOLS])
                assert ack["tools"] == sorted([*DIRECT, *TASK_TOOLS])
                assert (await client.settled(sid, "ok"))["outcome"] == "completed"
                assert [call["params"]["name"] for call in client.calls] == ["task_status"]
                names = {item["name"] for item in server.requests[0]["body"]["tools"]}
                assert names == set(DIRECT) | set(TASK_TOOLS)
    run(exercise())


def test_the_task_manager_reaches_only_its_directory_and_links(tmp_path):
    async def exercise():
        _, installed = require_dsh()
        with MessagesServer([]) as server:
            async with raw_runner(tmp_path, installed, env=guard_env(tmp_path, server.port)) as (_, send, receive):
                client = Client(send, receive)
                await client.start()
                link = tmp_path / "linked"
                link.mkdir()
                (link / "linked.txt").write_text("LINKED-CONTENT-POSITIVE-CONTROL")
                params = task_manager(tmp_path, server, direct=True, links=[link])
                cwd = Path(params["cwd"])
                (cwd / "inside.txt").write_text("INSIDE-CONTENT-POSITIVE-CONTROL")
                outside = tmp_path / "outside.txt"
                outside.write_text("OUTSIDE-CONTENT-MUST-NOT-LEAK")
                (cwd / "escape.txt").symlink_to(outside)
                calls = [tool("read", {"file_path": str(outside)}), tool("read", {"file_path": "../outside.txt"}),
                    tool("read", {"file_path": "escape.txt"}),
                    tool("write", {"file_path": str(tmp_path / "created.txt"), "content": "bad"}),
                    bash("pwd", workdir=str(tmp_path)),
                    tool("read", {"file_path": "inside.txt"}), tool("read", {"file_path": str(link / "linked.txt")}),
                    tool("write", {"file_path": str(link / "made.txt"), "content": "LINK-WRITABLE"})]
                server.replies.extend([[call] for call in calls] + [["Done"]])
                sid = (await client.call("session/new", params))["session_id"]
                await client.prompt(sid)
                assert (await client.settled(sid))["outcome"] == "completed"
                results = client.updates(sid, kind="tool_result")
                assert len(results) == len(calls)
                for result in results[:5]:
                    assert result["is_error"] and "LOOPER_PATH" in result["text"], result
                assert "INSIDE-CONTENT-POSITIVE-CONTROL" in results[5]["text"] and not results[5]["is_error"]
                assert "LINKED-CONTENT-POSITIVE-CONTROL" in results[6]["text"] and not results[6]["is_error"]
                assert not results[7]["is_error"] and (link / "made.txt").read_text() == "LINK-WRITABLE"
                assert not (tmp_path / "created.txt").exists()
                for request in server.requests:
                    assert "OUTSIDE-CONTENT-MUST-NOT-LEAK" not in str(request["body"]["messages"])
    run(exercise())
