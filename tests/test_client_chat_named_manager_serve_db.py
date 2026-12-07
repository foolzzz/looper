"""An API client chatting with a named Manager, through a real server and its HTTP API.

The Manager keeps its persona and its task scope, but the turn runs in the client's own session with that Manager:
its tools are the Manager's tools the client allowlist names, it holds only the client's conversation, and a client
turn cannot confirm. Naming the default Manager explicitly is the same as naming none.

The Manager's runtime is a scripted stand-in: it lists the tools of the real MCP server it is started with and calls
the ones the message names (``SCRIPT: [...]``), so the tool list and every call go through the real MCP server, HTTP
and ops path. Runs only when LOOPER_TEST_DATABASE_URL points at a disposable database.
"""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from evals.prompt_regression import dialogs, runner
from looper.agents import session_visibility
from looper.agents.ops.client_policy import MESSAGE
from tests.db_support import DSN, fresh_database_without_recording
from tests.fake_claude import fake_claude

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

WIDE_PERSONA = "PERSONA_WIDE_6b2d: you are the release desk's assistant."
DESK_PERSONA = "PERSONA_DESK_0e5c: you are the support desk's assistant."
OPERATOR_MARKER, OPERATOR_LATER_MARKER = "MARKER_OPERATOR_WIDE_4c1e", "MARKER_OPERATOR_WIDE_LATER_77d0"
CLIENT_MARKER, DEFAULT_MARKER = "MARKER_CLIENT_WIDE_a93f", "MARKER_CLIENT_DEFAULT_51be"
BACKGROUND = "BACKGROUND_ORIGINAL_3f80"
# The API client's tools, written out: a change to the client allowlist must show up here.
CLIENT_TOOLS = {"looper_tasks", "looper_task_create", "looper_task_control", "looper_task_instruct"}

# The Manager's runtime: one process per session, each logging what it was started with and every turn it took.
STAND_IN = r'''
import json, os, re, sys
from pathlib import Path
if "--version" in sys.argv:
    print("2.1.328")
    sys.exit(0)
from evals.prompt_regression.fake_claude import _Stdin, _answer, _emit, _mcp, _user_text
args = sys.argv[1:]
prompt = "".join(Path(args[args.index(flag) + 1]).read_text()
                 for flag in ("--system-prompt-file", "--append-system-prompt-file") if flag in args)
stdin = _Stdin()
if "--mcp-config" not in args or "## Looper's tools" not in prompt:
    stdin.readline(timeout=10)  # not a Manager (a task's Planner): answer once and end
    _answer("stand-in-other", "{}", 0.0)
    sys.exit(0)
rpc = _mcp(args)
session = f"stand-in-{os.getpid()}"

def record(entry):
    with open(LOG, "a", encoding="utf-8") as out:
        out.write(json.dumps({"pid": os.getpid(), "cwd": os.getcwd(), **entry}) + "\n")

mcp_config = args[args.index("--mcp-config") + 1]
if not mcp_config.lstrip().startswith("{"):
    mcp_config = Path(mcp_config).read_text()
record({"event": "start", "prompt": prompt, "argv": args, "mcp_servers": sorted(json.loads(mcp_config)["mcpServers"])})
turns = 0
while (line := stdin.readline()) is not None:
    if not line.strip() or json.loads(line).get("type") != "user":
        continue
    turns += 1
    text = _user_text(line)
    tools = sorted(tool["name"] for tool in rpc("tools/list", {})["result"]["tools"])
    record({"event": "turn", "text": text, "tools": tools})
    script = re.search(r"SCRIPT: (\[.*\])", text)
    noted = re.search(r"confirmation_id[^A-Za-z0-9]{1,8}(c-[0-9a-f]{12})", text)  # a confirmation Looper noted
    confirmation = noted.group(1) if noted else None
    for n, step in enumerate(json.loads(script.group(1)) if script else []):
        arguments = json.loads(json.dumps(step["args"]).replace("$CONFIRMATION", confirmation or "none"))
        _emit({"type": "assistant", "session_id": session, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": f"toolu_{os.getpid()}_{turns}_{n}", "name": "mcp__looper__" + step["tool"],
             "input": arguments}]}})
        reply = rpc("tools/call", {"name": step["tool"], "arguments": arguments})
        try:
            answer = json.loads(reply["result"]["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            answer = {"raw": reply}
        confirmation = answer.get("confirmation_id") or confirmation
        record({"event": "call", "tool": step["tool"], "arguments": arguments, "answer": answer})
    _answer(session, "done", 0.0)
'''


def _stand_ins(binaries: Path, log: Path) -> None:
    binaries.mkdir()
    fake_claude(binaries / "claude", f"LOG = {str(log)!r}\n" + STAND_IN)
    for name in ("codex", "omp", "pi", "dsh", "grok", "cursor-agent", "agent", "ttadk", "coco"):
        binary = binaries / name
        binary.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(76)\n")
        binary.chmod(0o755)


def _entries(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _client_chat(api: runner.Api, token: str, body: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """``POST /api/v1/chat/send`` with an API client's token; its server-sent events, once the reply is final."""
    request = urllib.request.Request(api.base_url + "/api/v1/chat/send", data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=120) as response:
        events = dialogs._sse_events(response.read().decode("utf-8"))
    assert events and events[0][0] == "accepted", events
    assert any(kind == "final" for kind, _ in events), events
    return events


def _script(marker: str, *steps: tuple[str, dict[str, Any]]) -> str:
    return f"{marker} SCRIPT: " + json.dumps([{"tool": tool, "args": args} for tool, args in steps])


def _turn_of(entries: list[dict[str, Any]], marker: str) -> tuple[dict[str, Any], dict[str, Any], list[dict]]:
    """The process start, the turn and the calls of the turn whose message carries ``marker``."""
    index = next(i for i, e in enumerate(entries) if e["event"] == "turn" and marker in e["text"])
    turn = entries[index]
    start = next(e for e in entries if e["event"] == "start" and e["pid"] == turn["pid"])
    calls = []
    for entry in entries[index + 1:]:
        if entry["pid"] != turn["pid"]:
            continue
        if entry["event"] != "call":
            break
        calls.append(entry)
    return start, turn, calls


def _restricted_launch(start: dict[str, Any]) -> bool:
    argv = start["argv"]
    value = lambda flag: argv[argv.index(flag) + 1] if flag in argv else None  # noqa: E731
    return (value("--tools") == "" and value("--allowedTools") == "mcp__looper__*"
            and "--dangerously-skip-permissions" not in argv
            and start["mcp_servers"] == ["looper"])


def _forbidden(call: dict[str, Any]) -> bool:
    answer = call["answer"]
    return answer.get("status") == "error" and (answer.get("error") or {}).get("code") == "forbidden"


def _rows(url: str, query: str) -> list[dict[str, Any]]:
    async def read() -> list[dict[str, Any]]:
        conn = await asyncpg.connect(url)
        try:
            return [dict(row) for row in await conn.fetch(query)]
        finally:
            await conn.close()

    return asyncio.run(read())


def _serve(tmp_path: Path, url: str) -> Any:
    runtime, home, binaries = tmp_path / "runtime", tmp_path / "home", tmp_path / "bin"
    home.mkdir()
    _stand_ins(binaries, tmp_path / "manager.jsonl")
    return runner.running_server(database_url=url, runtime_root=runtime, bin_dir=binaries, home=home,
                                 notes_root=home / "notes", log_path=tmp_path / "serve.log")


def _setup(api: runner.Api, tmp_path: Path, manager: dict[str, Any]) -> tuple[str, str]:
    """A project, a scenario Manager made from ``manager`` and an API client; the Manager's id and the client's token."""
    assert not api.base_url.endswith(":8767")
    work = tmp_path / "work"
    work.mkdir()
    api.post("/api/v1/ops/projects/create", {"name": "p1", "work_dir": str(work), "background": BACKGROUND})
    created = api.post("/api/v1/managers/create", {"task_policy": "free", "enabled": True, **manager})
    token = api.post("/api/v1/clients/create", {"name": "agent-a"})["result"]["token"]
    return created["result"]["manager"]["id"], token


def test_a_client_naming_a_manager_gets_its_own_session_with_only_the_client_tools(tmp_path: Path) -> None:
    log = tmp_path / "manager.jsonl"
    with fresh_database_without_recording(str(DSN)) as (url, _), _serve(tmp_path, url) as api:
        wide, token = _setup(api, tmp_path, {"key": "wide", "name": "Wide", "system_prompt": WIDE_PERSONA,
                                             "tools": "all", "task_scope": "all"})
        dialogs._ask(api, "web-operator-wide", f"{OPERATOR_MARKER} hello", timeout=60, database_url=url,
                     manager="wide")
        events = _client_chat(api, token, {"manager_id": wide, "text": _script(
            CLIENT_MARKER,
            ("looper_projects", {"action": "update", "project": "p1", "background": "BACKGROUND_FROM_CLIENT"}),
            ("looper_config_export", {}),
            ("looper_settings", {"action": "set", "values": {"harness_prompt": "HARNESS_FROM_CLIENT"}}),
            ("looper_task_create", {"project": "brand-new", "work_dir": str(tmp_path / "new"),
                                    "title": "New", "requirement": "Build it"}),
            ("looper_confirm", {"confirmation_id": "$CONFIRMATION"}))})
        assert events[0][1]["manager_id"] == wide
        conversation = events[0][1]["conversation_id"]
        # A second try in the same conversation: the client cannot confirm.
        _client_chat(api, token, {"manager_id": wide, "conversation_id": conversation, "text": _script(
            "MARKER_CLIENT_CONFIRM_c2", ("looper_confirm", {"confirmation_id": "$CONFIRMATION"}))})
        named = _client_chat(api, token, {"manager_id": "manager", "text": _script(
            DEFAULT_MARKER,
            ("looper_projects", {"action": "update", "project": "p1", "background": "BACKGROUND_FROM_DEFAULT"}),
            ("looper_confirm", {"confirmation_id": "none"}))})
        assert named[0][1]["manager_id"] == "manager"
        dialogs._ask(api, "web-operator-wide", f"{OPERATOR_LATER_MARKER} again", timeout=60, database_url=url,
                     manager="wide")
        backgrounds = _rows(url, "SELECT name, background FROM projects ORDER BY name")
        harness = _rows(url, "SELECT 1 FROM agent_setting_layers WHERE harness_prompt LIKE '%HARNESS_FROM_CLIENT%'")
    main_dir = (tmp_path / "runtime" / "manager").resolve()  # the default Manager's main session works here

    entries = _entries(log)
    # The scenario Manager with every tool: the client's turn has exactly the client tools, and keeps the persona.
    start, turn, calls = _turn_of(entries, CLIENT_MARKER)
    assert set(turn["tools"]) == CLIENT_TOOLS, turn["tools"]
    assert WIDE_PERSONA in start["prompt"] and session_visibility.CLIENT_CONTRACT.splitlines()[0] in start["prompt"]
    assert "## Looper's tools (required)" not in start["prompt"]  # not the operator's tool contract
    # The process has no built-in tools and only Looper's own MCP server, like the default Manager's client session.
    assert _restricted_launch(start), start["argv"]
    assert [c["tool"] for c in calls] == ["looper_projects", "looper_config_export", "looper_settings",
                                          "looper_task_create", "looper_confirm"]
    assert all(_forbidden(c) for c in calls[:3]), calls[:3]
    asked, confirmed = calls[3]["answer"], calls[4]
    assert _forbidden(calls[3]) and asked["error"]["message"] == MESSAGE, asked  # a new project and a directory wait for the operator
    assert _forbidden(confirmed), confirmed  # nothing waits for the client to confirm
    _, _, retried = _turn_of(entries, "MARKER_CLIENT_CONFIRM_c2")
    assert len(retried) == 1 and _forbidden(retried[0]), retried
    assert backgrounds == [{"name": "p1", "background": BACKGROUND}]  # no project changed, none created
    assert harness == []
    # The default Manager named explicitly: the client's own session there, never its main.
    named_start, named_turn, named_calls = _turn_of(entries, DEFAULT_MARKER)
    assert set(named_turn["tools"]) == CLIENT_TOOLS, named_turn["tools"]
    assert Path(named_start["cwd"]).resolve() != main_dir
    assert WIDE_PERSONA not in named_start["prompt"]
    assert _restricted_launch(named_start), named_start["argv"]
    assert len(named_calls) == 2 and all(_forbidden(c) for c in named_calls), named_calls
    # Each client and Manager has its own session; the client's never holds the operator's conversation with the
    # Manager, and the operator's never holds the client's.
    operator = {e["pid"] for e in entries if e["event"] == "turn" and OPERATOR_MARKER in e["text"]}
    later = {e["pid"] for e in entries if e["event"] == "turn" and OPERATOR_LATER_MARKER in e["text"]}
    assert operator and later and turn["pid"] not in operator | later and named_turn["pid"] != turn["pid"]
    for entry in entries:
        seen = entry.get("text", "") + entry.get("prompt", "")
        if entry["pid"] in (turn["pid"], named_turn["pid"]):
            assert OPERATOR_MARKER not in seen and OPERATOR_LATER_MARKER not in seen, entry
        if entry["pid"] in operator | later:
            assert CLIENT_MARKER not in seen and DEFAULT_MARKER not in seen, entry


def test_a_client_lists_creates_and_starts_a_task_through_a_tasks_only_manager(tmp_path: Path) -> None:
    log = tmp_path / "manager.jsonl"
    with fresh_database_without_recording(str(DSN)) as (url, _), _serve(tmp_path, url) as api:
        desk, token = _setup(api, tmp_path, {"key": "desk", "name": "Desk", "system_prompt": DESK_PERSONA,
                                             "tools": "tasks", "task_scope": "own"})
        events = _client_chat(api, token, {"manager_id": desk, "text": _script(
            "MARKER_DESK_CREATE_9a",
            ("looper_tasks", {"action": "list"}),
            ("looper_task_create", {"project": "p1", "title": "Desk task", "requirement": "Write the notes"}),
            ("looper_schedules", {"action": "list"}),
            ("looper_task_gate_reply", {"task_id": "none", "answer": "yes"}))})
        assert events[0][1]["manager_id"] == desk
        _, _, created = _turn_of(_entries(log), "MARKER_DESK_CREATE_9a")
        task_id = created[1]["answer"]["result"]["task_id"]
        _client_chat(api, token, {"manager_id": desk, "conversation_id": events[0][1]["conversation_id"],
                                  "text": _script("MARKER_DESK_START_9b",
                                                  ("looper_task_control", {"task_id": task_id, "action": "start"}))})
        tasks = _rows(url, "SELECT id, manager_id, title FROM tasks")

    entries = _entries(log)
    start, turn, calls = _turn_of(entries, "MARKER_DESK_CREATE_9a")
    # A tasks-only Manager's tools, of them only the client's: its schedules, projects, gate reply and confirmation
    # are not the client's.
    assert set(turn["tools"]) == CLIENT_TOOLS, turn["tools"]
    assert DESK_PERSONA in start["prompt"]
    assert _restricted_launch(start), start["argv"]
    assert "You see and act on only the tasks you created." in start["prompt"]  # its task scope
    assert [c["answer"].get("status") for c in calls[:2]] == ["ok", "ok"], calls
    assert _forbidden(calls[2]) and _forbidden(calls[3]), calls[2:]
    assert tasks == [{"id": task_id, "manager_id": desk, "title": "Desk task"}]
    _, _, started = _turn_of(entries, "MARKER_DESK_START_9b")
    assert started[0]["answer"].get("status") == "ok" and started[0]["answer"]["result"]["started"] is True, started
