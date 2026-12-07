"""The Manager must always answer a chat message, even when Claude fails."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_fixtures import profile_json

from fake_claude import fake_claude
from library_fixtures import ALPHA_SKILL, DEMO_PLUGIN, plugin_dirs
from looper.agents import proc_tree
from looper.agents.agent_settings import DEFAULT_HARNESS_PROMPT
from looper.agents.bus import MessageBus
from looper.agents.claude_cli import ISOLATION_ID, isolation_args
from looper.agents.message import MANAGER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers.manager import TOOLS_CONTRACT, ManagerAgent, ManagerConfig
from tests.db_support import until

WEB = channel_address("web")


def _fake_claude(tmp: Path, body: str) -> str:
    """A stand-in `claude` binary that saves its argv and the system prompt its file holds."""
    return fake_claude(tmp / "fake-claude", (
        "import json, os, sys, time\n"
        "open('argv.json', 'w').write(json.dumps(sys.argv[1:]))\n"
        "if any(f in sys.argv for f in ('--append-system-prompt-file', '--system-prompt-file')):\n"
        "    prompt = open(sys.argv[sys.argv.index(next(f for f in ('--append-system-prompt-file', '--system-prompt-file') if f in sys.argv)) + 1], encoding='utf-8').read()\n"
        "    open('prompts.jsonl', 'a').write(json.dumps(prompt) + '\\n')\n"
        f"{body}\n"
    ))


def _ask(body: str) -> dict[str, Any]:
    """Send one chat message to a Manager backed by a fake claude.

    Returns the final reply ``text``, the streamed ``deltas``, the fake's
    ``argv`` and, when the fake wrote one, its ``pid``.
    """

    async def _run() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(
                config=ManagerConfig(claude_bin=_fake_claude(root, body), work_dir=root),
                runtime_root=root,
            )
            manager._bus = bus
            await manager._handle(MessageEnvelope.create(
                source=WEB,
                target=MANAGER_ADDRESS,
                message_type=MessageType.USER_MESSAGE,
                payload={"text": "hello"},
                correlation_id="corr-1",
            ))
            await manager.stop()
            replies = []
            deltas = []
            queue = bus.get_queue(WEB.agent_id)
            while not queue.empty():
                envelope = queue.get_nowait()
                if envelope.message_type == MessageType.AGENT_REPLY:
                    replies.append(envelope)
                elif envelope.message_type == MessageType.STATUS_UPDATE and envelope.payload.get("delta"):
                    deltas.append(envelope.payload["text"])
            await bus.shutdown()
            assert len(replies) == 1, "the Manager must send exactly one final reply"
            assert replies[0].correlation_id == "corr-1"
            pid_file = root / "pid"
            return {
                "text": replies[0].payload["text"],
                "deltas": deltas,
                "argv": json.loads((root / "argv.json").read_text()),
                "prompts": _prompts(root),
                "pid": int(pid_file.read_text()) if pid_file.exists() else None,
            }

    return asyncio.run(_run())


def _prompts(root: Path) -> list[str]:
    """The system prompt each started fake read from its file."""
    path = root / "prompts.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("root", ["", "/srv/projects"])
@pytest.mark.parametrize("manager_id", ["manager", "scoped-manager"])
def test_project_directory_contract_matches_the_configured_root(monkeypatch, tmp_path, root, manager_id):
    from dataclasses import replace
    from looper.agents import projects
    from looper.agents.agent_settings import resolve
    from looper.agents.tiers.manager import default_definition, scope_contract

    monkeypatch.setattr(projects, "projects_root", lambda: root)
    definition = replace(default_definition(), id=manager_id)
    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path, definition=definition)
    prompt = manager._composed_prompt(resolve("manager", {}))
    contract = prompt.text.split("## Looper's tools (required)", 1)[1]
    contract = "## Looper's tools (required)" + contract
    if manager_id != "manager":
        suffix = "\n" + scope_contract(definition, has_templates=False)
        assert contract.endswith(suffix)
        contract = contract[:-len(suffix)]
    if root:
        assert "/srv/projects/<name>" in contract
        assert "do not ask the user for a directory" in contract
        assert "A new project, or one without a default, needs the user" not in contract
    else:
        # The unconfigured contract is byte-identical to the reviewed one (since: a group chat is shown only the
        # question whether to start or enable).
        assert _sha(contract) == "41f2b15165aa64aeff54c7fb9108cce3fed2cd8d9973a88dd477d3423cacf448"


@pytest.mark.usefixtures("agent_db")
class TestManagerReply:
    def test_reply_is_recorded(self, agent_db: Any) -> None:
        # Claude's init line lists every tool and skill; it can exceed 64 KiB.
        asked = _ask(
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'model': 'claude-x', 'session_id': 's-9',\n"
            "                  'tools': ['t' * 200_000]}))\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'hi'}]}}))\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'hi'}))"
        )
        start = agent_db.start_record.await_args.kwargs
        assert start["agent_id"] == "manager" and start["input_text"] == "hello"
        command = start["metadata"]["command"]
        # The system prompt is a file named by its hash, not an argument.
        assert "--append-system-prompt" not in command
        (system_prompt,) = asked["prompts"]
        assert Path(command[command.index("--system-prompt-file") + 1]).name == f"{_sha(system_prompt)}.md"
        # The Manager has three layers (no project, no task): its harness, its role, then the placement rule.
        assert start["metadata"]["system_prompt"] == system_prompt
        assert system_prompt.startswith(f"{DEFAULT_HARNESS_PROMPT}\n\nYou are the Manager Agent")
        assert system_prompt.endswith(TOOLS_CONTRACT)
        assert "do not wait or poll inside the turn" in TOOLS_CONTRACT
        assert "Looper brings the task's" in TOOLS_CONTRACT
        assert start["metadata"]["system_prompt_sha256"] == _sha(system_prompt)
        layers = start["metadata"]["prompt_layers"]
        assert layers["harness"] == {"source": "builtin", "sha256": _sha(DEFAULT_HARNESS_PROMPT)}
        assert layers["role"]["config_id"] == "manager" and layers["role"]["recommended"] is True
        assert (layers["project"], layers["task"]) == (None, None)
        assert layers["contract"] == {"name": "TOOLS_CONTRACT", "sha256": _sha(TOOLS_CONTRACT)}
        assert layers["isolation"] == ISOLATION_ID
        finish = agent_db.finish_record.await_args.kwargs
        assert (finish["status"], finish["output_text"], finish["model"], finish["session_id"]) == (
            "completed", "hi", "claude-x", "s-9")
        assert asked["text"] == "hi"

    def test_read_failure_is_reported_and_claude_is_killed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from looper.agents import claude_cli

        async def _broken_lines(stream: Any) -> Any:
            yield await stream.readline()
            raise OSError("pipe broke")

        monkeypatch.setattr(claude_cli, "iter_lines", _broken_lines)
        reply = _ask(
            "open('pid', 'w').write(str(os.getpid()))\n"
            "print('{}', flush=True)\n"
            "time.sleep(30)"
        )
        text, pid = reply["text"], reply["pid"]
        assert "pipe broke" in text
        assert "Manager" in text
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)  # type: ignore[arg-type]


def _delta(text: str, parent: str | None = None) -> str:
    event = {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        "parent_tool_use_id": parent,
    }
    return f"print(json.dumps({event!r}), flush=True)\n"


def _message(text: str, parent: str | None = None) -> str:
    event = {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": text}]},
        "parent_tool_use_id": parent,
    }
    return f"print(json.dumps({event!r}), flush=True)\n"


_RESULT = "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False}))\n"


@pytest.mark.usefixtures("agent_db")
class TestManagerStreaming:
    @pytest.mark.parametrize(("body", "deltas", "text"), [
        # Each partial chunk is pushed once; the full message is not pushed again.
        (_delta("杭州") + _delta("是浙江") + _delta("的省会。") + _message("杭州是浙江的省会。"),
         ["杭州", "是浙江", "的省会。"], "杭州是浙江的省会。"),
        # Without partial chunks, whole messages still stream.
        (_message("first part. ") + _message("second part."), ["first part. ", "second part."],
         "first part. second part."),
        # A subagent's output stays internal.
        (_delta("internal note", parent="toolu_1") + _message("internal note", parent="toolu_1")
         + _delta("答案") + _message("答案"), ["答案"], "答案"),
    ], ids=["partials", "whole-messages", "subagent"])
    def test_reply_streams_token_by_token(self, body: str, deltas: list[str], text: str) -> None:
        reply = _ask(body + _RESULT)
        assert "--include-partial-messages" in reply["argv"]
        assert (reply["deltas"], reply["text"]) == (deltas, text)


def _tool_use(name: str = "Read") -> str:
    event = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_1", "name": name,
                                                          "input": {}}]}, "parent_tool_use_id": None}
    return f"print(json.dumps({event!r}), flush=True)\n"


def _result(text: str | None) -> str:
    """The turn's result; Claude Code puts the text of the turn's last assistant message in ``result``."""
    event = {"type": "result", "subtype": "success", "is_error": False, "session_id": "s-1",
             **({"result": text} if text is not None else {})}
    return f"print(json.dumps({event!r}), flush=True)\n"


_NARRATION = "正在查看 notes.txt。"
_ANSWER = "notes.txt 里有三项待办。"


@pytest.mark.usefixtures("agent_db")
class TestManagerFinalAnswer:
    """The reply is the turn's final answer (its result's text): what Claude wrote before its tool calls streams,
    but is neither sent as the reply nor recorded as it."""

    def test_narration_before_a_tool_call_streams_but_is_not_the_reply(self, agent_db: Any) -> None:
        asked = _ask(_message(_NARRATION) + _tool_use() + _message(_ANSWER) + _result(_ANSWER))
        assert asked["text"] == _ANSWER
        assert agent_db.finish_record.await_args.kwargs["output_text"] == _ANSWER
        assert asked["deltas"] == [_NARRATION, _ANSWER]

    @pytest.mark.parametrize(("body", "reply"), [
        (_message("你好！") + _result("你好！"), "你好！"),
        # Ended on a tool call, with no final text: what it wrote, so nothing is lost.
        (_message(_NARRATION) + _tool_use() + _result(None), _NARRATION),
    ], ids=["one-text-block", "no-final-text"])
    def test_one_text_block_or_no_final_text(self, body: str, reply: str) -> None:
        assert _ask(body)["text"] == reply

    def test_with_agent_teams_each_result_answers_its_own_turn(self, agent_db: Any) -> None:
        """A teammate's later message is a turn of Claude's own with a result of its own (#80): the user's turn
        is answered with its result, and the turn of its own with its own, each without the narration before it."""
        init = "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's-1'}), flush=True)\n"
        body = (
            "sys.stdin.readline()\n"
            + init + _message("先派一个队友去算。") + _tool_use("Agent") + _message("已派出队友。") + _result("已派出队友。")
            + init + _message("队友回报了，我核对一下。") + _tool_use() + _message("队友算出 42。") + _result("队友算出 42。")
            + "sys.stdin.readline()\n"
        )
        chat = _session_with(agent_db, body, ["算一下 6*7，交给队友"])
        assert sorted((r.reply_to is None, r.payload["text"]) for r in chat["replies"]) == [
            (False, "已派出队友。"), (True, "队友算出 42。")]
        assert sorted(run["output_text"] for run in chat["runs"]) == ["已派出队友。", "队友算出 42。"]


def _resident(*, exit_after: int | None = None, die_on: int | None = None, ignore_eof: bool = False) -> str:
    """A fake claude that reads user turns from stdin like the real one.

    It appends its pid to ``pids`` on start and answers each turn with
    ``turn N: <message>`` (the user's message, after the context sections)
    and a result. Like Claude, the result's ``total_cost_usd`` is the
    session's running total (0.25 per turn): a process started with
    ``--resume`` carries on from the total the session had (kept in
    ``session_cost``). It exits on EOF, after turn ``exit_after``, or
    without a result during turn ``die_on``. With ``ignore_eof`` it keeps
    running after stdin closes.
    """
    return (
        "open('pids', 'a').write(f'{os.getpid()}\\n')\n"
        "turn = 0\n"
        "cost = float(open('session_cost').read()) if '--resume' in sys.argv and os.path.exists('session_cost') else 0.0\n"
        "for line in sys.stdin:\n"
        "    turn += 1\n"
        "    text = json.loads(line)['message']['content'].rpartition('\\n\\n')[2]\n"
        "    print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1'}), flush=True)\n"
        f"    if turn == {die_on!r}:\n"
        "        sys.exit(3)\n"
        "    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': f'turn {turn}: {text}'}]}}), flush=True)\n"
        "    cost += 0.25\n"
        "    open('session_cost', 'w').write(str(cost))\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': 'sess-1',\n"
        "                      'total_cost_usd': cost}), flush=True)\n"
        f"    if turn == {exit_after!r}:\n"
        "        break\n"
        + ("time.sleep(30)\n" if ignore_eof else "")
    )


def _forgetting() -> str:
    """Like Claude given a ``--resume`` id it no longer has: an error result, no init; else ``_resident()``."""
    return (
        "if '--resume' in sys.argv:\n"
        "    sys.stdin.readline()\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'num_turns': 0, 'total_cost_usd': 0, 'errors': ['No conversation found with session ID: gone']}), flush=True)\n"
        "    sys.exit(0)\n"
    ) + _resident()


def _converse(
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    messages: list[str],
    *,
    prompts: list[str] | None = None,
    rows: list[dict[str, Any]] | None = None,
    layers: list[list[dict[str, Any]]] | None = None,
    between: Any = None,
    saved_session: str | None = None,
    saved_totals: dict[str, Any] | None = None,
    saved_runtime: str | None = "claude-code",
) -> dict[str, Any]:
    """Send ``messages`` one at a time to one Manager backed by a fake claude, then stop it.

    ``prompts[i]`` is the system prompt the database holds for message ``i``
    (``rows[i]`` the whole manager row, instead) and ``layers[i]`` the agent
    setting layers' rows; ``between(spawned)`` runs before every message after
    the first. Returns the final ``replies``, every started Claude as
    ``(argv, process)`` in ``spawned`` with its launch keywords in
    ``launched``, whether each was ``running`` just before ``stop()``, the
    ``pids`` the fake logged and the work directory ``root``. ``saved_session`` (with ``saved_totals``, the
    running totals saved beside it) is what an earlier run of the server
    left; the fake's session then has spent ``saved_totals``' cost, and ``saved_runtime`` is the runtime type
    it belongs to. The saved session is kept in memory in place of ``agent_sessions``; the returned
    ``saved_session``, ``saved_totals`` and ``saved_runtime`` are what the Manager saved last.
    """
    from looper.db import agent_sessions, agent_setting_layers, role_configs

    sessions: dict[str, dict[str, Any]] = {}
    if saved_session is not None:  # a session saved by an earlier run of the server
        sessions["manager"] = {"session_id": saved_session, "session_totals": dict(saved_totals or {}),
                               "runtime_type": saved_runtime, "provider_id": "prov-claude-subscription"}

    async def _get_session(agent_id: str, **_: Any) -> dict[str, Any] | None:
        return sessions.get(agent_id)

    async def _save_session(agent_id: str, session_id: str | None, totals: Any, *, runtime_type: str | None = None,
                            provider_id: str | None = None, **_: Any) -> None:
        sessions[agent_id] = {"session_id": session_id, "session_totals": dict(totals), "runtime_type": runtime_type,
                              "provider_id": provider_id}

    monkeypatch.setattr(agent_sessions, "get_session", _get_session)
    monkeypatch.setattr(agent_sessions, "save_session", _save_session)

    spawned: list[tuple[list[str], Any]] = []
    launched: list[dict[str, Any]] = []
    real_exec = proc_tree._start_process

    async def _exec(*args: Any, **kwargs: Any) -> Any:
        process = await real_exec(*args, **kwargs)
        spawned.append(([str(a) for a in args[1:]], process))
        launched.append(kwargs)
        return process

    current: dict[str, int] = {"message": 0}

    async def _get_config(agent_id: str) -> dict[str, Any] | None:
        if rows:
            return dict(rows[current["message"]])
        if not prompts:
            return None
        return {"system_prompt": prompts[current["message"]]}

    async def _list_layers(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [dict(row) for row in layers[current["message"]]] if layers else []

    monkeypatch.setattr(proc_tree, "_start_process", _exec)
    monkeypatch.setattr(role_configs, "get_config", _get_config)
    monkeypatch.setattr(agent_setting_layers, "list_layers", _list_layers)

    async def _run() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if saved_totals is not None:  # the fake's session has spent them
                (root / "session_cost").write_text(str(saved_totals.get("cost_usd", 0.0)))
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(
                config=ManagerConfig(claude_bin=_fake_claude(root, body), work_dir=root),
                runtime_root=root,
            )
            manager._bus = bus
            queue = bus.get_queue(WEB.agent_id)
            replies: list[str] = []
            for index, text in enumerate(messages):
                current["message"] = index
                if index and between is not None:
                    await between(spawned)
                await manager._handle(MessageEnvelope.create(
                    source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": text}, correlation_id=f"corr-{index}",
                ))
                answers = []
                while not queue.empty():
                    envelope = queue.get_nowait()
                    if envelope.message_type == MessageType.AGENT_REPLY:
                        answers.append(envelope.payload["text"])
                assert len(answers) == 1, "each message gets exactly one final reply"
                replies.append(answers[0])
            running = [process.returncode is None for _, process in spawned]
            await manager.stop()
            await bus.shutdown()
            pid_file = root / "pids"
            pids = pid_file.read_text().split() if pid_file.exists() else []
            saved = sessions.get("manager") or {}
            return {"replies": replies, "spawned": spawned, "launched": launched, "running": running, "pids": pids,
                    "prompts": _prompts(root), "root": root, "files": sorted(p.name for p in root.rglob("*.json")),
                    "saved_session": saved.get("session_id"), "saved_totals": saved.get("session_totals"),
                    "saved_runtime": saved.get("runtime_type")}

    return asyncio.run(_run())


def _flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


def _assert_unrestricted(argv: list[str]) -> None:
    """The shared permission flags, once, and nothing that narrows the tools or the permissions again but the denied
    tools that reach other Claude Code sessions."""
    from looper.agents.claude_cli import permission_args

    flags = permission_args()
    assert any(argv[i:i + len(flags)] == flags for i in range(len(argv)))
    assert argv.count("--dangerously-skip-permissions") == 1
    assert argv.count("--disallowedTools") == 1 and _flag(argv, "--disallowedTools") in (
        "ListAgents", "ListAgents,SendMessage")
    assert not {"--tools", "--allowedTools", "--permission-mode"} & set(argv)


async def _first_claude_exits(spawned: list[tuple[list[str], Any]]) -> None:
    await spawned[0][1].wait()


@pytest.mark.usefixtures("agent_db")
class TestManagerResidentClaude:
    def test_hook_block_before_init_does_not_retry_a_saved_session(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any,
    ) -> None:
        chat = _converse(monkeypatch, (
            "sys.stdin.readline()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'informational', 'content': "
            "'UserPromptSubmit operation blocked by hook: Request Blocked by Security Policy'}), flush=True)\n"
            "sys.stdin.read()\n"
        ), ["hello"], saved_session="sess-1")
        error = (f"Claude Code's hook blocked the prompt in {chat['root']}: Request Blocked by Security Policy. "
                 "This is your organization's policy, not a Looper error; "
                 "run this project from a directory the policy allows.")
        assert len(chat["spawned"]) == 1
        assert error in chat["replies"][0]
        assert agent_db.finish_record.await_args.kwargs["error"] == error
        assert all(process.returncode is not None for _, process in chat["spawned"])

    def test_one_process_serves_every_message(self, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
        chat = _converse(monkeypatch, _resident(), ["hello", "again"])
        assert chat["replies"] == ["turn 1: hello", "turn 2: again"]
        assert len(chat["spawned"]) == 1 and len(chat["pids"]) == 1
        # Each message is still one recorded run, with the resident process's command.
        starts = [call.kwargs for call in agent_db.start_record.await_args_list]
        assert [start["input_text"] for start in starts] == ["hello", "again"]
        assert all(start["metadata"]["command"][1:] == chat["spawned"][0][0] for start in starts)
        finishes = [call.kwargs for call in agent_db.finish_record.await_args_list]
        assert [finish["status"] for finish in finishes] == ["completed", "completed"]
        # Claude reports the process's running cost; each record holds its own turn's share.
        assert [finish["cost_usd"] for finish in finishes] == [0.25, 0.25]

    def test_messages_go_on_stdin_not_in_argv(self, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
        # The Manager's launch; what the shared flags hold is tested in test_claude_cli.
        chat = _converse(monkeypatch, _resident(), ["hello"])
        ((argv, _),) = chat["spawned"]
        assert _flag(argv, "--input-format") == "stream-json"
        assert _flag(argv, "--output-format") == "stream-json"
        # Claude echoes each message, so the Manager can tell its turns from the ones Claude runs on its own.
        assert {"--print", "--verbose", "--include-partial-messages", "--replay-user-messages"} <= set(argv)
        takes_value = {"--input-format", "--output-format", "--append-system-prompt-file", "--system-prompt-file", "--system-prompt-snapshot",
                       "--setting-sources", "--settings", "--resume", "--model", "--effort", "--allowedTools",
                       "--disallowedTools", "--plugin-dir", "--teammate-mode"}
        positional = [arg for i, arg in enumerate(argv) if not arg.startswith("--") and argv[i - 1] not in takes_value]
        assert positional == []
        assert _flag(argv, "--resume") is None  # no session yet
        # Isolated from the operator's configuration; the prompt file is read again on every start.
        isolation = isolation_args(chat["root"])
        at = argv.index(isolation[0])
        assert argv[at:at + len(isolation)] == isolation
        assert _flag(argv, "--system-prompt-snapshot") == "off"
        # Its tools and skills run without asking; without a library nothing is mounted or recorded.
        _assert_unrestricted(argv)
        assert "--plugin-dir" not in argv
        assert "library" not in agent_db.start_record.await_args.kwargs["metadata"]

    def test_claude_that_exited_is_restarted_with_its_session(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any,
    ) -> None:
        chat = _converse(monkeypatch, _resident(exit_after=1), ["hello", "again"], between=_first_claude_exits)
        assert chat["replies"] == ["turn 1: hello", "turn 1: again"]
        (first, _), (second, _) = chat["spawned"]
        assert _flag(first, "--resume") is None
        assert _flag(second, "--resume") == "sess-1"
        assert len(chat["pids"]) == 2
        # The resumed process reports the session's total (0.5); the turn spent 0.25 of it.
        assert [call.kwargs["cost_usd"] for call in agent_db.finish_record.await_args_list] == [0.25, 0.25]

    def test_claude_dying_mid_turn_is_reported_then_restarted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chat = _converse(monkeypatch, _resident(die_on=2), ["hello", "again", "third"])
        first, failed, third = chat["replies"]
        assert first == "turn 1: hello"
        assert "Manager" in failed and "3" in failed  # the exit code
        assert "Claude Code 没有返回内容（退出码 3）" in failed
        assert third == "turn 1: third"
        assert [_flag(argv, "--resume") for argv, _ in chat["spawned"]] == [None, "sess-1"]

    def test_a_turn_without_a_result_names_the_runtime_that_ran_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from looper.agents.runtimes.claude_code import ClaudeCodeRuntime

        # The failure text takes the launch's runtime label; a stand-in labelled OMP must not read "Claude Code".
        monkeypatch.setattr(ClaudeCodeRuntime, "label", "OMP")
        chat = _converse(monkeypatch, _resident(die_on=1), ["hello"])
        failed, = chat["replies"]
        assert "OMP 没有返回内容（退出码 3）" in failed and "Claude Code" not in failed

    def test_new_system_prompt_restarts_claude(self, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
        chat = _converse(monkeypatch, _resident(), ["hello", "again", "third"],
                         prompts=["prompt A", "prompt B", "prompt B"])
        assert chat["replies"] == ["turn 1: hello", "turn 1: again", "turn 2: third"]
        # The restarted process resumes the session and reports its running total (0.5, then 0.75);
        # each record holds only its own turn's share.
        assert [call.kwargs["cost_usd"] for call in agent_db.finish_record.await_args_list] == [0.25, 0.25, 0.25]
        (first, _), (second, _) = chat["spawned"]
        first_prompt, second_prompt = chat["prompts"]
        assert first_prompt.startswith(f"{DEFAULT_HARNESS_PROMPT}\n\nprompt A")
        assert second_prompt.startswith(f"{DEFAULT_HARNESS_PROMPT}\n\nprompt B")
        # A new prompt is a new file named by its hash; each turn records the hash it ran with.
        assert Path(_flag(first, "--system-prompt-file") or "").name == f"{_sha(first_prompt)}.md"
        assert Path(_flag(second, "--system-prompt-file") or "").name == f"{_sha(second_prompt)}.md"
        starts = [call.kwargs["metadata"] for call in agent_db.start_record.await_args_list]
        assert [m["system_prompt_sha256"] for m in starts] == [_sha(first_prompt), _sha(second_prompt),
                                                              _sha(second_prompt)]
        assert [m["prompt_layers"]["role"]["recommended"] for m in starts] == [False, False, False]
        assert _flag(second, "--resume") == "sess-1"
        assert chat["running"] == [False, True]  # the old process was stopped and reaped

    def test_a_session_that_no_longer_exists_is_dropped_and_the_message_still_answered(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any,
    ) -> None:
        chat = _converse(monkeypatch, _forgetting(), ["hello", "again"], saved_session="gone",
                         saved_totals={"cost_usd": 0.1})
        assert chat["replies"] == ["turn 1: hello", "turn 2: again"]
        (first, _), (second, _) = chat["spawned"]
        assert _flag(first, "--resume") == "gone"
        assert _flag(second, "--resume") is None  # a new session, which the next message keeps
        errors = [call.kwargs["error"] for call in agent_db.finish_record.await_args_list]
        assert "session gone could not be resumed" in (errors[0] or "")
        assert errors[1:] == [None, None]
        # The dropped session takes its totals with it: its 0.1 is not taken off the new session's turns.
        assert [call.kwargs["cost_usd"] for call in agent_db.finish_record.await_args_list] == [None, 0.25, 0.25]
        assert (chat["saved_session"], chat["saved_totals"]) == ("sess-1", {"cost_usd": 0.5})

    def test_a_new_session_that_also_says_nothing_is_not_retried_again(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chat = _converse(monkeypatch, "sys.exit(1)", ["hello"], saved_session="gone")
        (reply,) = chat["replies"]
        assert "Manager" in reply  # the usual error reply, not a loop
        assert [_flag(argv, "--resume") for argv, _ in chat["spawned"]] == ["gone", None]

    def test_the_first_turn_after_a_server_restart_records_only_its_own_cost(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any,
    ) -> None:
        # An earlier run of the server left the session at $0.50, saved beside its id.
        chat = _converse(monkeypatch, _resident(), ["hello", "again"], saved_session="sess-1",
                         saved_totals={"cost_usd": 0.5})
        ((argv, _),) = chat["spawned"]
        assert _flag(argv, "--resume") == "sess-1"
        # The resumed Claude reports 0.75 and then 1.0: the session's running total.
        assert [call.kwargs["cost_usd"] for call in agent_db.finish_record.await_args_list] == [0.25, 0.25]
        # The total is saved again for the next restart, in the database: no session file is written.
        assert (chat["saved_session"], chat["saved_totals"]) == ("sess-1", {"cost_usd": 1.0})
        assert "session.json" not in chat["files"]

    @pytest.mark.parametrize(("saved_runtime", "resumed"), [
        (None, None),  # unknown runtime: only the bridge upgrade fills historical identities
        ("claude-code", "sess-1"),
        ("codex", None),  # another runtime's session: a new one starts
    ])
    def test_only_a_session_of_the_same_runtime_is_resumed(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any, saved_runtime: str | None, resumed: str | None,
    ) -> None:
        chat = _converse(monkeypatch, _resident(), ["hello"], saved_session="sess-1", saved_runtime=saved_runtime,
                         saved_totals={"cost_usd": 0.5})
        ((argv, _),) = chat["spawned"]
        assert _flag(argv, "--resume") == resumed
        assert chat["replies"] == ["turn 1: hello"]
        assert [call.kwargs["cost_usd"] for call in agent_db.finish_record.await_args_list] == [0.25]
        assert chat["saved_totals"] == {"cost_usd": 0.75 if resumed else 0.25}
        assert chat["saved_runtime"] == "claude-code"  # the session now belongs to the agent's runtime

    @pytest.mark.parametrize(("ignore_eof", "returncode"), [(False, 0), (True, -signal.SIGTERM)])
    def test_stop_ends_and_reaps_claude(
        self, monkeypatch: pytest.MonkeyPatch, ignore_eof: bool, returncode: int,
    ) -> None:
        from looper.agents import claude_cli

        if ignore_eof:  # it is ended only once the grace period is over: keep that short
            monkeypatch.setattr(claude_cli, "STOP_GRACE_SEC", 0.05)
        chat = _converse(monkeypatch, _resident(ignore_eof=ignore_eof), ["hello"])
        ((_, process),) = chat["spawned"]
        assert chat["running"] == [True]
        # Closing stdin ends Claude; one that keeps running is ended after the grace period.
        assert process.returncode == returncode


def _project(name: str, work_dir: str = "", description: str = "", project_id: str = "proj-111111111111") -> dict[str, Any]:
    return {"id": project_id, "name": name, "description": description, "work_dir": work_dir}


def _scripted(*answers: str) -> str:
    """A fake resident claude that answers its turns with ``answers`` in order (``<task id>`` in one becomes the
    last task id its turn names) and saves each user turn it gets to ``turns.jsonl``."""
    return (
        f"answers = {list(answers)!r}\n"
        "import re\n"
        "for index, line in enumerate(sys.stdin):\n"
        "    content = json.loads(line)['message']['content']\n"
        "    open('turns.jsonl', 'a').write(json.dumps(content) + '\\n')\n"
        "    # '<task id>' answers with the last task id the turn names, as Claude reads it from Looper's note.\n"
        "    named = re.findall(r'task-[0-9a-f]{12}', content)\n"
        "    text = answers[index].replace('<task id>', named[-1] if named else '')\n"
        "    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}), flush=True)\n"
        "    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': text}), flush=True)\n"
    )


def _task_chat(answers: list[str], messages: list[str | tuple[str, str]]) -> SimpleNamespace:
    """Send ``messages`` (text, or ``(text, chat)`` for a web chat session other than the default) one at a time
    to one Manager whose Claude answers with ``answers``; return each message's ``replies``, the TASK_REQUESTs
    and TASK_STARTs sent (``requests``, ``starts``; ``sent``: the types each message sent) and the user ``turns``
    Claude got."""

    async def _run() -> SimpleNamespace:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(
                config=ManagerConfig(claude_bin=_fake_claude(root, _scripted(*answers)), work_dir=root),
                runtime_root=root,
            )
            manager._bus = bus
            queue, router = bus.get_queue(WEB.agent_id), bus.get_queue("task-router")
            replies, sent, by_message = [], [], []
            for index, message in enumerate(messages):
                text, chat = message if isinstance(message, tuple) else (message, "chat-1")
                await manager._handle(MessageEnvelope.create(
                    source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": text, "channel_context": {"session_id": chat}}, correlation_id=f"corr-{index}",
                ))
                answers_sent = [e.payload["text"] for e in _drain(queue) if e.message_type == MessageType.AGENT_REPLY]
                assert len(answers_sent) == 1, "each message gets exactly one final reply"
                replies.append(answers_sent[0])
                sent += (envelopes := _drain(router))
                by_message.append([envelope.message_type for envelope in envelopes])
            await manager.stop()
            turns = [json.loads(line) for line in (root / "turns.jsonl").read_text().splitlines()]
            await bus.shutdown()
            return SimpleNamespace(
                replies=replies, turns=turns, sent=by_message,
                requests=[e for e in sent if e.message_type == MessageType.TASK_REQUEST],
                starts=[e for e in sent if e.message_type == MessageType.TASK_START],
            )

    return asyncio.run(_run())


def _channel_turns(messages: list[tuple[Any, ...]], *, read_quote: Any = None) -> list[str]:
    """Send each ``(source, channel_context, text)`` (and the rest of the payload, when a fourth item gives it) to
    one Manager, as that channel's adapter would, with ``read_quote`` as its channels' quote reader; return the user
    turns its Claude got."""

    async def _run() -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(
                config=ManagerConfig(claude_bin=_fake_claude(root, _scripted(*["ok"] * len(messages))), work_dir=root),
                runtime_root=root,
            )
            manager._bus = bus
            manager.read_quote = read_quote
            for index, (source, context, text, *more) in enumerate(messages):
                await manager._handle(MessageEnvelope.create(
                    source=source, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": text, "channel_context": context, **(more[0] if more else {})},
                    correlation_id=f"corr-{index}",
                    metadata={"origin_channel_id": source.agent_id},
                ))
            await manager.stop()
            turns = [json.loads(line) for line in (root / "turns.jsonl").read_text().splitlines()]
            await bus.shutdown()
            return turns

    return asyncio.run(_run())


def _drain(queue: Any) -> list[MessageEnvelope]:
    envelopes = []
    while not queue.empty():
        envelopes.append(queue.get_nowait())
    return envelopes


@pytest.mark.usefixtures("agent_db")
class TestManagerTurnSections:
    def test_projects_and_ready_tasks_start_each_user_turn(self, agent_db: Any) -> None:
        agent_db.list_projects.return_value = [
            _project("tetris", "/srv/tetris", "falling\nblocks " + "x" * 100),
            _project("notes", project_id="proj-222222222222"),
        ]
        agent_db.list_tasks.return_value = [
            {"id": "task-aaaaaaaaaaaa", "project_name": "tetris", "goal_id": "old", "requirement": "an older one"}]
        (turn,) = _task_chat(["ok"], ["确认"]).turns
        lines = turn.splitlines()
        assert lines[0] == "Projects:"
        assert lines[1].startswith("  - tetris (default directory /srv/tetris): falling blocks xxx")
        assert len(lines[1].partition("): ")[2]) == 80  # the description, cut to 80 characters
        assert lines[2] == "  - notes (no default directory)"
        agent_db.list_tasks.assert_awaited_with(limit=10, status="init", manager_id="manager", project_ids=None)
        assert "  - task-aaaaaaaaaaaa (project tetris, goal old): an older one" in lines
        assert lines[-1] == "确认"

    @pytest.mark.parametrize("views_images", [True, False])
    def test_attachments_follow_the_message_and_describe_runtime_limits(self, tmp_path, views_images):
        from looper.agents.chat_attachments import Attachment, AttachmentKind, AttachmentState
        from looper.agents.runtimes import ImageInput

        image = tmp_path / "screenshot.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        attachments = (
            Attachment(index=1, kind=AttachmentKind.IMAGE, state=AttachmentState.SAVED,
                       name="screenshot.png", source="web", path=str(image), mime="image/png", size=251187),
            Attachment(index=2, kind=AttachmentKind.IMAGE, state=AttachmentState.TOO_LARGE,
                       name="photo", source="web", told=True),
        )
        agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        image_input = ImageInput.READ_TOOL if views_images else ImageInput.NONE
        turn = asyncio.run(agent._build_user_message("read these", channel="Channel: the Looper dashboard chat",
                                                     attachments=attachments, image_input=image_input))
        ending = ("Open one with your file-reading tool when the message needs it." if views_images else
                  "Open a file with your file-reading tool when the message needs it; your runtime cannot view "
                  "images, so if the user asks what an image shows, say you cannot see it.")
        assert turn == "\n".join([
            "Projects:", "  (none yet)", "", "Channel: the Looper dashboard chat", "", "read these", "",
            "Attachments sent with this message (kept on this machine for 7 days; never put their paths in a reply):",
            f'  1. image "screenshot.png" (image/png, 245.3 KB): {image}',
            '  2. image "photo": not received (larger than 20 MB); the user was told', ending,
        ])

    def test_no_attachments_keeps_the_existing_turn_text(self, tmp_path):
        agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        assert asyncio.run(agent._build_user_message("hello", channel="Channel: the Looper dashboard chat")) == (
            "Projects:\n  (none yet)\n\nChannel: the Looper dashboard chat\n\nhello")

    def test_handle_reads_saved_attachments_into_the_runtime_turn_without_changing_recorded_text(self, tmp_path, agent_db):
        from looper.agents.chat_attachments import store_upload

        async def run():
            saved = store_upload(tmp_path, "web", "message", [("note.txt", b"the code word")])
            bus = MessageBus(runtime_root=tmp_path)
            manager = ManagerAgent(config=ManagerConfig(
                claude_bin=_fake_claude(tmp_path, _scripted("received")), work_dir=tmp_path), runtime_root=tmp_path)
            manager._bus = bus
            try:
                await manager._handle(MessageEnvelope.create(
                    source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": "read this", "attachments": [item.to_payload() for item in saved]},
                    correlation_id="attachment-turn"))
            finally:
                await manager.stop()
                await bus.shutdown()
            (turn,) = [json.loads(line) for line in (tmp_path / "turns.jsonl").read_text().splitlines()]
            assert f'  1. file "note.txt" (text/plain, 13 B): {saved[0].path}' in turn
            assert turn.endswith("Open one with your file-reading tool when the message needs it.")
            assert agent_db.start_record.await_args.kwargs["input_text"] == "read this"

        asyncio.run(run())

    @pytest.mark.parametrize("scope", ["all", "own", "projects"])
    @pytest.mark.parametrize("failed_section", [0, 1, 2])
    def test_scope_read_failure_keeps_each_turn_sections_own_result(
        self, agent_db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str, failed_section: int,
    ) -> None:
        from dataclasses import replace
        from unittest.mock import AsyncMock

        from looper.agents.ops.service import ManagerOps, Platform, scope_for
        from looper.agents.tiers.manager import default_definition
        from looper.agents.managers_api import ManagerTools, TaskScope

        definition = default_definition()
        definition = replace(definition, tools=ManagerTools.TASKS,
            task_scope=TaskScope(scope), scope_project_ids=("proj-test",) if scope == "projects" else ())
        agent = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=tmp_path),
                             runtime_root=tmp_path, definition=definition)
        configured_scope = scope_for(definition)
        ops = ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:9", scope=configured_scope)
        agent.ops = ops
        results = [configured_scope] * 3
        results[failed_section] = RuntimeError("scope temporarily unavailable")
        monkeypatch.setattr(ops, "current_scope", AsyncMock(side_effect=results))
        agent_db.list_projects.return_value = [_project("readable project")]
        agent_db.list_tasks.return_value = [{"id": "readable-task", "project_name": "readable project",
                                             "requirement": "ready work"}]
        text = asyncio.run(agent._build_user_message("hi"))
        labels = ["Projects", "Ready tasks", "Open gates"]
        for index, label in enumerate(labels):
            assert (f"{label}: (could not be read)" in text) == (index == failed_section)
        assert ("readable project" in text.split("\n\n")[0]) == (failed_section != 0)
        assert ("readable-task" in text) == (failed_section != 1)


LARK = channel_address("lark", "channel-lark")
TELEGRAM = channel_address("telegram", "channel-telegram")


@pytest.mark.usefixtures("agent_db")
class TestManagerChannelLine:
    """The dashboard chat, Lark and Telegram share the Manager's session, so each turn says where its message came
    from, on the line just before it."""

    def test_each_message_names_its_own_channel(self) -> None:
        turns = _channel_turns([
            (WEB, {"session_id": "chat-1"}, "the dashboard asks"),
            (LARK, {"chat_id": "oc_1", "sender_id": "ou_1"}, "hi"),
            (TELEGRAM, {"chat_id": 42, "user_id": 42}, "hi again"),
            (TELEGRAM, {"chat_id": -100123, "user_id": 42}, "hi all"),
            (LARK, {"chat_id": "oc_team", "chat_type": "group", "sender_id": "ou_1", "sender_name": "Ada Lovelace"},
             "what runs now?"),
            (LARK, {"chat_id": "oc_team", "chat_type": "group", "sender_id": "ou_2", "sender_name": "ou_2"}, "and?"),
        ])
        assert [turn.split("\n\n")[-2:] for turn in turns] == [
            ["Channel: the Looper dashboard chat", "the dashboard asks"],
            ["Channel: a Lark direct message", "hi"],
            ["Channel: a Telegram direct message", "hi again"],
            ["Channel: a Telegram group chat", "hi all"],
            # A Lark group names who wrote: the allowlist's name for them, else their open_id.
            ["Channel: a Lark group chat, from Ada Lovelace", "what runs now?"],
            ["Channel: a Lark group chat, from ou_2", "and?"],
        ]

    def test_a_message_through_loopercli_names_its_client(self) -> None:
        turns = _channel_turns([
            (WEB, {"session_id": "cli-1", "client": {"id": "client-1", "name": "laptop"}}, "please build it"),
            (WEB, {"session_id": "cli-2", "client": {"id": "", "name": "x"}}, "hi"),
            (WEB, {"session_id": "cli-3", "client": "laptop"}, "hello"),
        ])
        assert [turn.split("\n\n")[-2:] for turn in turns] == [
            ['Channel: loopercli, client "laptop" (the user works in their own coding agent, which writes these '
             "messages for them)", "please build it"],
            ["Channel: the Looper dashboard chat", "hi"],
            ["Channel: the Looper dashboard chat", "hello"],
        ]


_GROUP = {"chat_id": "oc_team", "chat_type": "group", "sender_id": "ou_1", "sender_name": "Ada Lovelace"}


def _quote_ref(kind: str = "reply") -> dict[str, str]:
    from looper.agents.channels.lark_quote import QuoteKind, QuoteRef

    ref = QuoteRef("channel-lark", "oc_team", "om_in", QuoteKind(kind), parent_id="" if kind == "forward" else "om_f")
    return ref.to_payload()


@pytest.mark.usefixtures("agent_db")
def test_the_quote_is_read_as_the_turn_is_prepared_and_follows_the_users_words(tmp_path: Path) -> None:
    """What a Lark message replies to or forwards is read through its channel while the turn is prepared, and comes
    after the user's words as quoted content, within the quote's size cap, its images numbered after the message's
    own; a message with no words of its own but a quote is answered too."""
    from looper.agents.channels import lark_quote
    from looper.agents.chat_attachments import Attachment, AttachmentKind, AttachmentState

    def item(message_id: str, msg_type: str, text: str, **fields: Any) -> dict[str, Any]:
        return {"message_id": message_id, "msg_type": msg_type, "create_time": "1763350000000",
                "sender": {"id": "ou_2", "sender_type": "user"}, "body": {"content": json.dumps({"text": text})},
                **fields}

    children = [item(f"om_{n}", "text", "x" * 2_000, upper_message_id="om_f") for n in range(60)]
    quote, _ = lark_quote.build(lark_quote.QuoteKind.REPLY, "om_f", [item("om_f", "merge_forward", ""), *children],
                                names={"ou_2": "Bob"})
    image = Attachment(2, AttachmentKind.IMAGE, AttachmentState.SAVED, "image.png", "lark",
                       path=str(tmp_path / "2.png"), mime="image/png", size=8)
    reads: list[tuple[Any, int]] = []

    async def read_quote(ref: Any, *, after: int) -> Any:
        reads.append((ref, after))
        return lark_quote.QuoteRead((quote,), (image,))

    own = {"attachments": [{"index": 1, "kind": "image", "state": "failed", "name": "own.png", "source": "lark",
                            "reason": "timed out"}]}
    turns = _channel_turns([(LARK, _GROUP, "summarize this", {"quote_ref": _quote_ref(), **own}),
                            (LARK, _GROUP, "", {"quote_ref": _quote_ref()})], read_quote=read_quote)
    assert [(ref.to_payload(), after) for ref, after in reads] == [(_quote_ref(), 1), (_quote_ref(), 0)]
    for turn, words in zip(turns, ("summarize this", ""), strict=True):
        _, found, block = turn.partition(f"Channel: a Lark group chat, from Ada Lovelace\n\n{words}\n\n")
        assert found
        assert block.startswith(lark_quote.INTRO + '\n<lark_quote id="om_f" type="merge_forward" from="Bob" '
                                'note="the message this one replies to: a merged forward of 60 messages')
        quoted, _, attachments = block.partition("\n</lark_quote>\n\n")
        assert quoted.endswith("\n… 55 more not shown") and len(quoted) <= lark_quote.BLOCK_MAX + 500
        assert attachments.startswith("Attachments sent with this message")
        assert ("1. image \"own.png\": not received (timed out)" in attachments) is bool(words)
        assert f'2. image "image.png" (image/png, 8 B): {tmp_path / "2.png"}' in attachments


@pytest.mark.usefixtures("agent_db")
@pytest.mark.parametrize("failure", ["no reader", "unavailable", "internal error", "hangs"])
def test_a_quote_that_cannot_be_read_says_so_and_the_message_is_answered(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from looper.agents.channels import lark_quote
    from looper.agents.tiers import manager as manager_module

    monkeypatch.setattr(manager_module, "QUOTE_READ_SEC", 0.2)

    async def read_quote(ref: Any, *, after: int) -> Any:
        if failure == "unavailable":
            raise lark_quote.QuoteUnavailable("channel-lark is not running")
        if failure == "hangs":
            await asyncio.Event().wait()
        raise RuntimeError("a renderer bug")

    (turn,) = _channel_turns([(LARK, _GROUP, "", {"quote_ref": _quote_ref("forward")})],
                             read_quote=None if failure == "no reader" else read_quote)
    reason = {"internal error": "internal error", "hangs": "timeout"}.get(failure, "channel not running")
    assert turn.endswith('<lark_quote id="om_in" note="could not be read">\n'
                         f"[quoted message om_in could not be read: {reason}]\n</lark_quote>")


@pytest.mark.usefixtures("agent_db")
def test_a_replayed_message_reads_its_quote_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The journal keeps the message with its reference, never what it quotes: a server that stops while it reads
    leaves it unacknowledged, and the next one's Manager reads the quote again."""
    from looper.agents.channels import lark_quote

    async def main() -> None:
        envelope = MessageEnvelope.create(
            source=LARK, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE, correlation_id="corr-q",
            payload={"text": "what does it say?", "quote_ref": _quote_ref(), "channel_context": _GROUP},
            metadata={"origin_channel_id": "channel-lark"})
        reading, reads, turns = asyncio.Event(), [], []

        async def stuck(ref: Any, *, after: int) -> Any:
            reads.append(ref)
            reading.set()
            await asyncio.Event().wait()

        async def read(ref: Any, *, after: int) -> Any:
            reads.append(ref)
            return lark_quote.unread(ref, "recalled")

        async def model(self: Any, token: Any, prepared: Any) -> str:
            turns.append(prepared.turn_text)
            return "ok"

        monkeypatch.setattr(ManagerAgent, "_run_prepared", model)
        bus = MessageBus(runtime_root=tmp_path)
        await bus.start()
        first = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=tmp_path), runtime_root=tmp_path)
        first.read_quote = stuck
        await first.start(bus)
        await bus.publish(envelope)
        await asyncio.wait_for(reading.wait(), 5)
        first._task.cancel()  # the server is gone mid-read: nothing acknowledged
        await asyncio.gather(first._task, return_exceptions=True)
        (journaled,) = bus.journal.undelivered()
        assert journaled.payload["quote_ref"] == _quote_ref() and "quoted" not in journaled.payload
        await bus.shutdown()

        restarted = MessageBus(runtime_root=tmp_path)
        await restarted.start()
        second = ManagerAgent(config=ManagerConfig(claude_bin="claude", work_dir=tmp_path), runtime_root=tmp_path)
        second.read_quote = read
        await second.start(restarted)
        try:
            await until(lambda: bool(turns), timeout=10)
            assert [ref.to_payload() for ref in reads] == [_quote_ref(), _quote_ref()]
            assert "what does it say?\n\n" + lark_quote.INTRO in turns[0]
            assert "[quoted message om_f could not be read: recalled]" in turns[0]
        finally:
            await second.stop()
            await restarted.shutdown()

    asyncio.run(main())


def _system(**values: Any) -> dict[str, Any]:
    return {"scope": "system", **values}


def _manager(**values: Any) -> dict[str, Any]:
    return {"scope": "role", "role": "manager", **values}


@pytest.mark.usefixtures("agent_db")
class TestManagerHarnessAndLaunch:
    """The Manager's settings are the system layer's and its role layer's (it
    spans every project). Changing its harness, model or environment restarts
    its Claude, which resumes the session."""

    def test_three_layers_with_the_managers_own_harness(self, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
        row = {"system_prompt": "You manage."}
        # A project's layer never reaches the Manager.
        layers = [_system(harness_prompt="DEFAULT"), _manager(harness_prompt="MANAGER HARNESS"),
                  {"scope": "project", "project_id": "proj-1", "harness_prompt": "PROJECT", "profile": profile_json("haiku")}]
        chat = _converse(monkeypatch, _resident(), ["hello"], rows=[row], layers=[layers])
        (prompt,) = chat["prompts"]
        assert prompt == f"MANAGER HARNESS\n\nYou manage.\n\n{TOOLS_CONTRACT}"
        metadata = agent_db.start_record.await_args.kwargs["metadata"]
        assert metadata["prompt_layers"]["harness"] == {"source": "role", "sha256": _sha("MANAGER HARNESS")}
        assert metadata["model_choice"]["model"] == "opus"
        (spawned, _), = chat["spawned"]
        assert _flag(spawned, "--model") == "opus"

    @pytest.mark.parametrize("change", ["harness", "override", "model"])
    def test_a_changed_harness_or_model_restarts_claude_resuming_its_session(
        self, monkeypatch: pytest.MonkeyPatch, change: str,
    ) -> None:
        before = [_system(harness_prompt="V1")]
        after = [_system(harness_prompt="V2" if change == "harness" else "V1"),
                 *([_manager(harness_prompt="OWN")] if change == "override" else []),
                 *([_manager(profile=profile_json("sonnet"))] if change == "model" else [])]
        row = {"system_prompt": "M."}
        chat = _converse(monkeypatch, _resident(), ["hello", "again"], rows=[row, row], layers=[before, after])
        assert chat["replies"] == ["turn 1: hello", "turn 1: again"]  # a new process for the second message
        (first, _), (second, _) = chat["spawned"]
        assert (_flag(first, "--resume"), _flag(second, "--resume")) == (None, "sess-1")
        assert chat["running"] == [False, True]
        if change == "model":  # the built-in default, then the Manager's role layer
            assert (_flag(first, "--model"), _flag(second, "--model")) == ("opus", "sonnet")

    def test_a_changed_environment_restarts_claude_with_it(self, monkeypatch: pytest.MonkeyPatch, agent_db: Any) -> None:
        monkeypatch.setenv("LOOPER_SERVER_SIDE", "kept")
        env = [[_system(env=[{"key": "LOOPER_TEST_FLAVOUR", "value": flavour}])] for flavour in ("mint", "mint", "lime")]
        chat = _converse(monkeypatch, _resident(), ["hello", "again", "third"], layers=env)
        assert chat["replies"] == ["turn 1: hello", "turn 2: again", "turn 1: third"]
        assert [k["env"]["LOOPER_TEST_FLAVOUR"] for k in chat["launched"]] == ["mint", "lime"]
        assert all("LOOPER_SERVER_SIDE" not in k["env"] for k in chat["launched"])
        (first, _), (second, _) = chat["spawned"]
        assert first == [arg for arg in second if arg not in ("--resume", "sess-1")]  # only the env changed
        recorded = [call.kwargs["metadata"]["env"]["keys"] for call in agent_db.start_record.await_args_list]
        assert recorded == [{"LOOPER_TEST_FLAVOUR": _sha(f)} for f in ("mint", "mint", "lime")]


@pytest.mark.usefixtures("agent_db")
class TestManagerLibrary:
    """The Manager loads the plugins and the skills plugin installed for it
    globally; a change to that set restarts its Claude, which resumes the
    session."""

    def test_the_command_carries_the_enabled_plugins_and_the_skills_plugin(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any, enabled_library: Any,
    ) -> None:
        demo, alpha = enabled_library(DEMO_PLUGIN, ALPHA_SKILL)
        chat = _converse(monkeypatch, _resident(), ["hello"])
        ((argv, _),) = chat["spawned"]
        plugin, skills = plugin_dirs(argv)
        assert plugin.endswith(f"/.local/library/{demo['sha256']}/demo") and skills.endswith("/personal")
        # Skills need no approval of their own: the Manager runs without permission prompts.
        _assert_unrestricted(argv)
        library = agent_db.start_record.await_args.kwargs["metadata"]["library"]
        assert library["items"] == [
            {"kind": "plugin", "name": "demo@market", "sha256": demo["sha256"], "plugin": "demo", "scope": "global"},
            {"kind": "skill", "name": "alpha", "sha256": alpha["sha256"], "plugin": "personal", "scope": "global"}]
        assert (library["role"], library["project_id"], len(library["sha256"])) == ("manager", None, 64)
        assert agent_db.list_installed.await_args.args == ("manager", None)

    def test_a_changed_library_restarts_claude_resuming_its_session(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any, enabled_library: Any,
    ) -> None:
        enabled_library(DEMO_PLUGIN, ALPHA_SKILL)

        async def _disable_alpha(spawned: Any) -> None:
            enabled_library(DEMO_PLUGIN)

        chat = _converse(monkeypatch, _resident(), ["hello", "again", "third"], between=_disable_alpha)
        assert chat["replies"] == ["turn 1: hello", "turn 1: again", "turn 2: third"]
        (first, _), (second, _) = chat["spawned"]
        assert (_flag(first, "--resume"), _flag(second, "--resume")) == (None, "sess-1")
        assert len(plugin_dirs(first)) == 2 and len(plugin_dirs(second)) == 1
        recorded = [call.kwargs["metadata"]["library"] for call in agent_db.start_record.await_args_list]
        assert [[i["name"] for i in r["items"]] for r in recorded] == [
            ["demo@market", "alpha"], ["demo@market"], ["demo@market"]]
        assert recorded[0]["sha256"] != recorded[1]["sha256"] == recorded[2]["sha256"]


def _session_with(agent_db: Any, body: str, messages: list[str]) -> dict[str, Any]:
    """Send ``messages`` from one web chat session to a Manager backed by a fake claude.

    Returns the ``sent`` envelopes, every reply envelope in the order the
    channel got them, and each recorded run (its start and finish keywords,
    paired by record id).
    """
    ids = iter(range(1, 100))
    agent_db.start_record.side_effect = lambda **_: next(ids)

    async def _run() -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bus = MessageBus(runtime_root=root)
            manager = ManagerAgent(
                config=ManagerConfig(claude_bin=_fake_claude(root, body), work_dir=root), runtime_root=root,
            )
            manager._bus = bus
            sent = []
            for index, text in enumerate(messages):
                envelope = MessageEnvelope.create(
                    source=WEB, target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
                    payload={"text": text, "channel_context": {"session_id": "chat-1"}},
                    correlation_id=f"corr-{index}", metadata={"origin_channel_id": WEB.agent_id},
                )
                sent.append(envelope)
                await manager._handle(envelope)
            await manager.stop()
            queue = bus.get_queue(WEB.agent_id)
            replies = []
            while not queue.empty():
                envelope = queue.get_nowait()
                if envelope.message_type == MessageType.AGENT_REPLY:
                    replies.append(envelope)
            await bus.shutdown()
            return {"sent": sent, "replies": replies, "state": agent_db.store.sessions["manager"]}

    chat = asyncio.run(_run())
    starts = [(call.kwargs, record_id) for call, record_id in
              zip(agent_db.start_record.await_args_list, range(1, 100))]
    finishes = {call.args[0]: call.kwargs for call in agent_db.finish_record.await_args_list}
    chat["runs"] = [{**start, **finishes[record_id], "metadata": {
        **start["metadata"], **finishes[record_id].get("metadata", {}),
    }} for start, record_id in starts]
    return chat


@pytest.mark.usefixtures("agent_db")
class TestManagerAutonomousTurns:
    """Claude Code runs a turn of its own once background work ends (recorded, tests/claude_stream_replay.py)."""

    def test_the_next_message_gets_its_own_answer_and_the_autonomous_turn_its_own_reply_and_run(
        self, agent_db: Any,
    ) -> None:
        from claude_stream_replay import replay_body

        chat = _session_with(agent_db, replay_body("background_agent"), ["start a background agent", "7*6?"])
        first, second = chat["sent"]
        answers = {m.message_id: [r.payload["text"] for r in chat["replies"] if r.reply_to == m.message_id]
                   for m in chat["sent"]}
        assert answers == {first.message_id: ["LAUNCHED"], second.message_id: ["42"]}
        # What Claude said on its own is a reply of its own, to the chat of the message it last answered.
        (own,) = [r for r in chat["replies"] if r.reply_to is None]
        assert own.payload["text"] == "Background task completed with result: **SUB-DONE-4417**"
        assert own.payload["autonomous"] is True and own.payload["chat_session_id"] == "chat-1"
        assert (own.target, own.correlation_id, own.metadata["origin_channel_id"]) == (WEB, "corr-0", WEB.agent_id)
        assert chat["replies"].index(own) < [r.reply_to for r in chat["replies"]].index(second.message_id)
        # Three runs, each with its own input, output and cost.
        from looper.agents.claude_cli import AUTONOMOUS_INPUT

        runs = {run["input_text"]: run for run in chat["runs"]}
        assert set(runs) == {"start a background agent", "7*6?", AUTONOMOUS_INPUT}
        autonomous = runs[AUTONOMOUS_INPUT]
        assert autonomous["metadata"]["autonomous"] is True and autonomous["agent_id"] == "manager"
        assert autonomous["output_text"] == own.payload["text"] and autonomous["status"] == "completed"
        assert runs["7*6?"]["output_text"] == "42"
        assert runs["start a background agent"]["cost_usd"] == pytest.approx(0.0130063)
        assert autonomous["cost_usd"] == pytest.approx(0.03359615 - 0.0130063)
        assert runs["7*6?"]["cost_usd"] == pytest.approx(0.03617515 - 0.03359615)
        # The saved running total covers all three, so a restart resumes from the right baseline.
        assert chat["state"]["session_totals"]["cost_usd"] == pytest.approx(0.03617515)
        # Every run is told apart; the user turns are not marked.
        assert [run["metadata"].get("autonomous") for run in chat["runs"]].count(True) == 1


@pytest.mark.usefixtures("agent_db")
class TestManagerProjectSkills:
    """The Manager spans every project, so it mounts and indexes nothing of a project's (knowledge or
    skills), only what is installed globally for it."""

    def test_the_manager_gets_no_project_skills_while_projects_have_some(
        self, monkeypatch: pytest.MonkeyPatch, agent_db: Any, enabled_library: Any, project_skills: Any,
        project_documents: Any,
    ) -> None:
        enabled_library(DEMO_PLUGIN)
        project_skills(("proj-1", "deploy-check", "Use before a deploy.", "Reply DEPLOY-OK."))
        project_documents(("text", "Glossary", "Terms", "MARKER-ALPHA"))
        chat = _converse(monkeypatch, _resident(), ["hello"])
        ((argv, _),) = chat["spawned"]
        (only,) = plugin_dirs(argv)  # the global plugin, nothing more
        assert only.endswith("/demo") and "/project" not in " ".join(plugin_dirs(argv))
        assert {call.args for call in agent_db.list_installed.await_args_list} == {("manager", None)}
        recorded = agent_db.start_record.await_args.kwargs["metadata"]["library"]
        assert [(i["name"], i["scope"]) for i in recorded["items"]] == [("demo@market", "global")]
        # Nor any project's knowledge: no mounted directory, no index, the documents never read.
        assert "--add-dir" not in argv
        assert "Project knowledge" not in chat["prompts"][0]
        agent_db.list_documents.assert_not_awaited()
        assert agent_db.start_record.await_args.kwargs["metadata"]["prompt_layers"]["project"] is None


def _codex_profile(executable: str) -> dict[str, Any]:
    """An Agent Profile on Codex with an API key provider, as the database gives it."""
    from looper.agents.profile_registry import (
        Endpoint, ModelSpec, ProviderSpec, ResolvedAgentProfile, ResolvedModel, RuntimeSpec,
    )
    from looper.agents.runtimes import ApiProtocol, AuthKind, VendorType, adapter
    from tests.test_agent_settings import _row

    provider = ProviderSpec("prov-cpa", "cpa", VendorType.CPA, AuthKind.API_KEY)
    model = ModelSpec("model-gpt-5.5", provider.id, "gpt-5.5", ApiProtocol.OPENAI_RESPONSES)
    resolved = ResolvedModel(model, provider, Endpoint(provider.id, model.protocol, "http://127.0.0.1:8317/v1"))
    runtime = RuntimeSpec("rt-codex", "codex", "codex", executable, adapter("codex").capabilities)
    return _row(ResolvedAgentProfile("agent-codex", "codex/gpt-5.5", runtime, model.id, resolved_model=resolved))


# A stand-in codex: one turn per process, a new thread unless resumed, answering "codex <thread>: <message>".
_CODEX = (
    "import json, os, sys\n"
    "args = sys.argv[1:]\n"
    "message = sys.stdin.read().rpartition('\\n\\n')[2]\n"
    "thread = args[args.index('resume') + 1] if 'resume' in args else 'thread-1'\n"
    "for event in ({'type': 'thread.started', 'thread_id': thread}, {'type': 'turn.started'},\n"
    "              {'type': 'item.completed', 'item': {'id': 'i0', 'type': 'agent_message', 'text': f'codex {thread}: {message}'}},\n"
    "              {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 0, 'output_tokens': 1}}):\n"
    "    print(json.dumps(event), flush=True)\n"
)


@pytest.mark.usefixtures("agent_db")
def test_the_manager_moves_to_codex_after_a_handoff_and_resumes_it_turn_by_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    from looper.db import profile_registry as db_registry

    monkeypatch.setattr(db_registry, "get_api_key", AsyncMock(return_value="sk-test-manager-codex"))
    # The run's prices come from the account's models: the one this profile runs.
    monkeypatch.setattr(db_registry, "list_models", AsyncMock(return_value=[
        {"id": "model-gpt-5.5", "provider_id": "prov-cpa", "name": "gpt-5.5", "protocol": "openai-responses",
         "context_window": None, "input_usd_per_mtok": None, "output_usd_per_mtok": None,
         "cache_read_usd_per_mtok": None, "cache_write_usd_per_mtok": None, "efforts": None,
         "background_model": None, "chat_dialect": None, "catalog_order": 0, "builtin": False}]))
    codex = fake_claude(tmp_path / "codex", _CODEX)
    on_codex = [_manager(profile=_codex_profile(codex))]
    chat = _converse(monkeypatch, _resident(), ["hello", "again", "third"], layers=[[], on_codex, on_codex])
    # Claude Code answers first; it writes the handoff before the Manager moves to Codex, which then resumes its
    # own session on the next message, one process per turn.
    assert chat["replies"][0] == "turn 1: hello"
    assert chat["replies"][1:] == ["codex thread-1: again", "codex thread-1: third"]
    claude, *codex_turns = [argv for argv, _ in chat["spawned"]]
    assert [a[a.index("resume") + 1] if "resume" in a else None for a in codex_turns] == [None, "thread-1"]
    assert all(a[0].startswith("CODEX_HOME=") and a[1] == codex and a[2] == "exec" for a in codex_turns)
    assert (chat["saved_session"], chat["saved_runtime"]) == ("thread-1", "codex")
