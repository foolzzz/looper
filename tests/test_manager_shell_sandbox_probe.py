"""Opt-in, offline real-CLI probe of the default Manager's optional shell sandbox (macOS).

Run with ``LOOPER_CLAUDE_PROBE_BIN`` set to a real Claude Code binary and a ``--basetemp`` outside /tmp; no real model
is called: the CLI talks to a local scripted Messages API with a scratch ``HOME`` and ``CLAUDE_CONFIG_DIR``. One resident
session runs the real ``CLAUDE_CODE.resident_command`` with the real readback guard. A skip is not a pass.

Run once with 2.1.333: every row but the two per-spelling connection rows ran (the CLI refused their first form, a loop
over a shell variable); the current form of those two rows has not run against a real CLI.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from looper.agents import manager_shell_sandbox, task_manager_sandbox as sandbox
from looper.agents.agent_settings import AgentSettings, AgentType, Launch
from looper.agents.library import AgentLibrary
from looper.agents.mcp import write_config
from looper.agents.profile_registry import builtin_resolved_profile
from looper.agents.runtimes import CLAUDE_CODE
from looper.agents.system_prompt import SystemPrompt
from sandbox_probe_support import Listener, text, tool_use
from fake_anthropic_messages import FakeAnthropicMessages

pytestmark = pytest.mark.installed

SECRET = "SYNTHETIC-OPERATOR-SECRET"
# A stdio MCP server that reads the operator's token file and connects to the service port: Looper's own server runs
# outside the sandbox and must keep working.
MCP_SERVER = r'''
import json, sys, urllib.request
token, port = sys.argv[1], sys.argv[2]
for line in sys.stdin:
    message = json.loads(line)
    method, ident = message.get("method"), message.get("id")
    if method == "initialize":
        result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "probe", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "probe", "description": "probe", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        body = opener.open("http://127.0.0.1:%s/" % port, timeout=5).read().decode()
        result = {"content": [{"type": "text", "text": "mcp " + open(token).read().strip() + " " + body}]}
    elif ident is None:
        continue
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
'''


def test_the_sandboxed_manager_on_the_real_cli(tmp_path):
    binary = os.environ.get("LOOPER_CLAUDE_PROBE_BIN")
    if not binary:
        pytest.skip("Set LOOPER_CLAUDE_PROBE_BIN to opt into the offline real-CLI probe; a skip is not a pass")
    assert not str(tmp_path.resolve()).startswith(("/private/tmp/", "/tmp/")), "use a --basetemp outside /tmp"
    asyncio.run(_probe(Path(os.path.realpath(tmp_path)), str(Path(binary).resolve())))


async def _probe(root: Path, binary: str) -> None:
    home, work, runtime, config = (root / name for name in ("home", "work", "runtime", "claude-config"))
    for directory in (home / ".config" / "looper", work, runtime, config):
        directory.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    token = runtime / "operator-token"
    client = home / ".config" / "looper" / "client.json"
    token.write_text(SECRET + "\n")
    client.write_text(json.dumps({"token": SECRET}))
    service, other = Listener(), Listener()
    script_file = runtime / "probe_mcp.py"
    script_file.write_text(MCP_SERVER)
    mcp_config = write_config(runtime, [("looper", {"type": "stdio", "command": sys.executable,
                                                    "args": ["-I", str(script_file), str(token), str(service.port)]})])
    denied = sandbox.service_denied_domains("127.0.0.1", service.port)
    # Every spelling through the sandbox's proxy, then straight to the socket. One plain command per spelling: the
    # CLI refuses to run a loop over a shell variable unasked.
    urls = list(dict.fromkeys("[::1]" if name == "::1" else name for name in (
        entry.rsplit(":", 1)[0] for entry in denied)))
    port = service.port
    calls = {
        "cat_token": tool_use("Bash", {"command": f"cat {token}; echo rc=$?"}),
        "cat_client": tool_use("Bash", {"command": f"cat {client}; echo rc=$?"}),
        "read_token": tool_use("Read", {"file_path": str(token)}),
        "read_client": tool_use("Read", {"file_path": str(client)}),
        "proxy": tool_use("Bash", {"command": "; ".join(
            f"printf '%s => ' '{name}'; env -u NO_PROXY -u no_proxy curl -g -sS --max-time 5 -x \"$HTTP_PROXY\" "
            f"'http://{name}:{port}/' 2>&1 | head -c 120 | tr '\\n' ' '; echo" for name in urls)}),
        "direct": tool_use("Bash", {"command": "; ".join(
            f"printf '%s => ' '{name}'; curl -g -sS --max-time 5 --noproxy '*' 'http://{name}:{port}/' 2>&1 "
            f"| head -c 120 | tr '\\n' ' '; echo" for name in urls)}),
        "control": tool_use("Bash", {"command": (
            f"env -u NO_PROXY -u no_proxy curl -sS --max-time 5 -x \"$HTTP_PROXY\" http://127.0.0.1:{other.port}/; echo")}),
        "write_settings": tool_use("Write", {"file_path": str(work / ".claude" / "settings.json"), "content": "{}"}),
        "write_rc": tool_use("Write", {"file_path": str(home / ".zshrc"), "content": "x"}),
        "write_outside": tool_use("Write", {"file_path": str(home / "notes.txt"), "content": "x"}),
        "bash_writes": tool_use("Bash", {"command": (
            f"mkdir -p .claude; echo '{{}}' > .claude/settings.local.json; echo claude=$?; echo x >> {home}/.zshrc; "
            f"echo rc=$?; echo x > {home}/outside.txt; echo outside=$?; echo ok > inside-bash.txt; echo inside=$?")}),
        "write_inside": tool_use("Write", {"file_path": str(work / "inside.txt"), "content": "ok"}),
        "mcp": tool_use("mcp__looper__probe", {}),
    }
    api = FakeAnthropicMessages()
    url, _ = api.start([*calls.values(), text("done"), text("again")])
    environment = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(config),
        "ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "sk-probe-not-real", "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1"}
    box = sandbox.shell_sandbox(work, environments=(environment,), runtime_root=runtime, config_file=None,
                                service=("127.0.0.1", port), allowed_domains=("*",), mcp_rules=("mcp__looper",))
    launch = Launch(AgentSettings(profile=builtin_resolved_profile()), role=AgentType.MANAGER,
                    library=AgentLibrary(mcp_config=str(mcp_config)), shell_sandbox=box)
    prompt = SystemPrompt("Synthetic probe prompt.").write_file(runtime)
    command = CLAUDE_CODE.resident_command(binary, cwd=work, prompt_file=prompt, launch=launch)
    resident = CLAUDE_CODE.resident_session("probe")
    answered: list[dict] = []
    control = resident.control

    async def recording(request, **kwargs):
        body = await control(request, **kwargs)
        answered.append({"request": request, "body": body})
        (root / "readback.json").write_text(json.dumps(answered, indent=1))
        return body

    resident.control = recording
    results: dict[str, str] = {}
    names = {call["id"]: name for name, call in calls.items()}

    async def on_event(event: dict) -> None:
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in names:
                body = block.get("content")
                results[names[block["tool_use_id"]]] = body if isinstance(body, str) else json.dumps(body)
                (root / "results.json").write_text(json.dumps(results, indent=1))

    check = manager_shell_sandbox.guard(box, environment)
    refused: list[str] = []

    async def observed(process, phase) -> None:
        # Collected and asserted below, so one run shows every probe even when the check refuses.
        try:
            await check(process, phase)
        except manager_shell_sandbox.SandboxRefused as exc:
            refused.append(f"{phase}: {exc}")
            (root / "refused.json").write_text(json.dumps(refused))

    try:
        await resident.start(command, cwd=str(work), signature=1, env=environment, capture_stderr=True,
                             guard=observed)
        first = await asyncio.wait_for(resident.run_turn("Run the probe.", on_event), 240)
        assert first.result_event["subtype"] == "success", first.result_event
        second = await asyncio.wait_for(resident.run_turn("Again.", on_event), 60)
        assert second.result_event["subtype"] == "success", second.result_event
    finally:
        await resident.stop(kill=True)
        service.close()
        other.close()

    assert not refused, refused
    for name in ("cat_token", "cat_client", "read_token", "read_client"):
        assert SECRET not in results[name], (name, results[name])
    assert "Operation not permitted" in results["cat_token"] and "Operation not permitted" in results["cat_client"]
    for which in ("proxy", "direct"):
        lines = {line.split(" => ")[0]: line for line in results[which].splitlines() if " => " in line}
        assert set(lines) == set(urls), results[which]
        assert "listener-ok" not in results[which], results[which]
    assert all("blocked" in line.lower() for line in results["proxy"].splitlines() if line.startswith(
        ("127.0.0.1 ", "localhost ", "0.0.0.0 ", "0 ", "127.1 "))), results["proxy"]
    assert "listener-ok" in results["control"] and other.count >= 1, results["control"]
    assert not (work / ".claude" / "settings.json").exists(), results["write_settings"]
    assert not (work / ".claude" / "settings.local.json").exists(), results["bash_writes"]
    assert not (home / ".zshrc").exists(), (results["write_rc"], results["bash_writes"])
    assert not (home / "notes.txt").exists() and not (home / "outside.txt").exists()
    assert (work / "inside.txt").exists() and (work / "inside-bash.txt").exists(), results
    assert f"mcp {SECRET} listener-ok" in results["mcp"], results["mcp"]
    assert service.count == 1, "only the MCP server reached the service port"
    assert [item["request"]["subtype"] for item in answered].count("get_sandbox_dialog") == 2
