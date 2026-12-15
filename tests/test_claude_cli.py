"""Launching the Claude Code CLI for an agent and recording its runs.

Covers reading stream-json output line by line with no line-length limit, the
flags that keep the operator's personal Claude Code configuration out of an
agent's run, the permission flags every agent but a Planner shares and a
Planner's read-only flags, the system prompt file flags, and the run record.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from fake_claude import fake_claude
from looper.agents.agent_settings import Access, AgentType
from looper.agents.claude_cli import isolation_args, iter_lines, system_prompt_args
from tests.launch_test_support import launch_use_id


def _priced_launch() -> Any:
    """A Claude Code launch with a provider Looper prices: m-main at $2 input and $10 output per million tokens."""
    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.profile_registry import CatalogModel, LegacyProviderSpec as ProviderSpec, RuntimeSpec
    from looper.agents.runtimes import ApiProtocol, AuthKind, adapter
    from tests.runtime_model_helpers import resolved_profile

    provider = ProviderSpec("prov-x", "x", AuthKind.API_KEY, frozenset({ApiProtocol.ANTHROPIC_MESSAGES}),
                            base_url="https://example.invalid/anthropic", api_key="test-key",
                            catalog=(CatalogModel("m-main", input_usd_per_mtok=2.0, output_usd_per_mtok=10.0),))
    runtime = RuntimeSpec("rt-claude-code", "claude-code", "claude-code", "", adapter("claude-code").capabilities)
    return Launch(AgentSettings(profile=resolved_profile("agent-x", "claude-code/m-main", runtime, provider, "m-main")), role=AgentType.TASK_MANAGER, use_id="task_manager")


def _builtin_launch(**fields: Any) -> Any:
    """A launch of the built-in profile with its resolved model binding."""
    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.profile_registry import builtin_resolved_profile

    fields.setdefault("role", AgentType.TASK_MANAGER)
    return Launch(AgentSettings(profile=builtin_resolved_profile()), **fields, use_id=launch_use_id(fields.get("role")))


def test_a_recorder_requires_its_launch_and_never_silently_defaults_to_claude_code() -> None:
    from looper.agents.claude_cli import ClaudeRunRecorder

    # A missing launch is refused at construction instead of silently recording as Claude Code.
    with pytest.raises(TypeError):
        ClaudeRunRecorder(agent_id="worker-1", task_id=None, command=["claude"], cwd="/tmp", input_text="go")

    launch = _builtin_launch()
    recorder = ClaudeRunRecorder(agent_id="worker-1", task_id=None, command=["claude"], cwd="/tmp",
                                 input_text="go", launch=launch)
    # The runtime and provider always come from the launch; a recorder without one raises rather than guessing.
    assert recorder._runtime() is launch.runtime
    recorder._launch = None
    with pytest.raises(RuntimeError, match="Launch"):
        recorder._runtime()
    with pytest.raises(RuntimeError, match="Launch"):
        recorder._provider()


@pytest.mark.parametrize("bypass", [
    {"NO_PROXY": "internal.example,.private.example"},
    {"no_proxy": "internal.example,.private.example"},
    {"NO_PROXY": "upper.example", "no_proxy": "lower.example"},
    {"NO_PROXY": "internal.example", "no_proxy": ""},
    {"NO_PROXY": "*"},
    {"NO_PROXY": "*", "no_proxy": ""},
    {},
])
def test_recording_preserves_effective_proxy_bypass(monkeypatch, bypass):
    import os
    from dataclasses import replace
    from urllib.request import getproxies_environment, proxy_bypass_environment
    from looper.agents.llmrec import LlmrecRoute

    launch = _builtin_launch()
    monkeypatch.setattr(os, "environ", {"HTTPS_PROXY": "http://proxy.example:8080", **bypass})
    before = getproxies_environment()
    recording = replace(launch, llmrec=LlmrecRoute("a" * 22, "http://127.0.0.1:9999/r/test", "https://model.example"))
    monkeypatch.setattr(os, "environ", recording.environment())
    after = getproxies_environment()
    for host in ("internal.example", "service.private.example", "upper.example", "lower.example", "external.example"):
        assert proxy_bypass_environment(host, after) == proxy_bypass_environment(host, before)
    assert proxy_bypass_environment("127.0.0.1", after)


@pytest.mark.parametrize("upstream,expected", [
    ("https://api.anthropic.com", "true"),
    ("https://API.ANTHROPIC.COM/v1", "true"),
    ("https://model.example", None),
    ("https://api.anthropic.com.example", None),
])
def test_recording_preserves_first_party_tool_search(upstream, expected):
    from dataclasses import replace
    from looper.agents.llmrec import LlmrecRoute

    launch = _builtin_launch()
    assert "ENABLE_TOOL_SEARCH" not in launch.environment()
    recording = replace(launch, llmrec=LlmrecRoute("a" * 22, "http://127.0.0.1:9999/r/test", upstream))
    assert recording.environment().get("ENABLE_TOOL_SEARCH") == expected


@pytest.mark.parametrize("source", ["settings", "provider"])
@pytest.mark.parametrize("value", ["false", "auto:5", ""])
def test_recording_respects_explicit_tool_search(source, value):
    from dataclasses import replace
    from looper.agents.llmrec import LlmrecRoute

    launch = _builtin_launch()
    env = (("ENABLE_TOOL_SEARCH", value),)
    if source == "settings":
        launch = replace(launch, settings=replace(launch.settings, env=env))
    else:
        resolved = launch.profile.resolved_model
        profile = replace(launch.profile, resolved_model=replace(
            resolved, provider=replace(resolved.provider, env=env)))
        launch = replace(launch, settings=replace(launch.settings, profile=profile))
    recording = replace(launch, llmrec=LlmrecRoute(
        "a" * 22, "http://127.0.0.1:9999/r/test", "https://api.anthropic.com"))
    assert recording.environment()["ENABLE_TOOL_SEARCH"] == value


def _lines(*chunks: bytes) -> list[bytes]:
    async def _run() -> list[bytes]:
        reader = asyncio.StreamReader()
        for chunk in chunks:
            reader.feed_data(chunk)
        reader.feed_eof()
        return [line async for line in iter_lines(reader)]

    return asyncio.run(_run())


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ((), []),
        ((b"a\nb\n",), [b"a\n", b"b\n"]),
        ((b"ab", b"c\nd", b"e\n"), [b"abc\n", b"de\n"]),
        ((b"a\n", b"tail"), [b"a\n", b"tail"]),
        ((b"\n\n",), [b"\n", b"\n"]),
    ],
)
def test_lines(chunks: tuple[bytes, ...], expected: list[bytes]) -> None:
    assert _lines(*chunks) == expected


def test_line_longer_than_any_reader_limit() -> None:
    # Larger than asyncio's 64 KiB default and the earlier 16 MiB cap.
    big = b"x" * (20 * 1024 * 1024)
    assert _lines(big[:7_000_000], big[7_000_000:] + b"\nnext\n") == [big + b"\n", b"next\n"]


@pytest.mark.parametrize(("kind", "subtype", "content"), [
    ("system", "informational", "UserPromptSubmit operation blocked by hook: policy reason"),
    ("system", "informational", "PreToolUse operation blocked by hook: policy reason"),
    ("assistant", "informational", "UserPromptSubmit operation blocked by hook: policy reason"),
    ("system", "init", "UserPromptSubmit operation blocked by hook: policy reason"),
    ("system", "informational", "Hook completed successfully"),
    ("system", "informational", None),
])
def test_only_a_prompt_hook_block_is_terminal(kind: str, subtype: str, content: str | None) -> None:
    from looper.agents.claude_cli import prompt_block

    blocked = prompt_block({"type": kind, "subtype": subtype, "content": content}, "/srv/project")
    if kind == "system" and subtype == "informational" and (content or "").startswith("UserPromptSubmit"):
        assert blocked is not None and blocked.reason == "policy reason"
    else:
        assert blocked is None


@pytest.mark.parametrize(("content", "reason"), [
    ("\npolicy reason\n\nOriginal prompt: private prompt\nmore context", "policy reason"),
    (" policy reason", "policy reason"),
    ("\nfirst line\nsecond line\n\nOriginal prompt: private prompt", "first line\nsecond line"),
    (" " + "x" * 400 + "\n\nOriginal prompt: private prompt", "x" * 300),
    (" " + "x" * 400, "x" * 300),
    ("", "no reason given"),
    ("\n \n\nOriginal prompt: private prompt", "no reason given"),
])
def test_prompt_block_keeps_only_the_bounded_hook_reason(content: str, reason: str) -> None:
    from looper.agents.claude_cli import prompt_block

    blocked = prompt_block({"type": "system", "subtype": "informational",
                            "content": "UserPromptSubmit operation blocked by hook:" + content}, "/srv/project")
    assert blocked is not None
    assert blocked.reason == reason
    assert "Original prompt:" not in str(blocked)
    assert "private prompt" not in str(blocked)


@pytest.mark.parametrize("is_verify", [False, True])
def test_prompt_block_never_records_or_reports_the_original_prompt(
    tmp_path: Path, agent_db: Any, is_verify: bool,
) -> None:
    from looper.agents.message import MessageEnvelope, MessageType, planner_address, worker_address
    from looper.agents.tiers.worker import WorkerConfig, WorkerPool

    sentinel = "PRIVATE_ORIGINAL_PROMPT_SENTINEL"
    reason = "Request Blocked by Security Policy"
    event = {"type": "system", "subtype": "informational", "content": (
        f"UserPromptSubmit operation blocked by hook:\n{reason}\n\nOriginal prompt: "
        + (f"{sentinel}\nRequirement and injected context\n" * 200)
    )}

    async def run() -> dict[str, Any]:
        command = fake_claude(tmp_path / "blocked-claude", (
            "import sys\n"
            "sys.stdin.readline()\n"
            f"print({json.dumps(event)!r}, flush=True)\n"
            "sys.stdin.read()\n"
        ))
        pool = WorkerPool(config=WorkerConfig(claude_bin=command), runtime_root=tmp_path)
        envelope = MessageEnvelope.create(
            source=planner_address("task-1"), target=worker_address("worker-1"),
            message_type=MessageType.WORK_ITEM,
            payload={"task_id": "step-1", "parent_task_id": "task-1", "instruction": "add the parser",
                     "context": {"work_dir": str(tmp_path)}},
        )
        return await asyncio.wait_for(pool._execute(envelope, is_verify=is_verify), timeout=5)

    outcome = asyncio.run(run())
    assert outcome["prompt_blocked"] == {"reason": reason, "work_dir": str(tmp_path)}
    record = agent_db.finish_record.await_args.kwargs
    assert record["status"] == "failed"
    assert record["error"] == outcome["error"]
    assert any(call.kwargs["summary"] == outcome["error"]
               for call in agent_db.insert_activity.await_args_list)
    assert agent_db.append_events.await_count > 0
    for value in (outcome, agent_db.start_record.await_args_list, agent_db.append_events.await_args_list,
                  agent_db.finish_record.await_args_list, agent_db.insert_activity.await_args_list):
        assert sentinel not in str(value)
        assert "Original prompt:" not in str(value)


@pytest.mark.parametrize("queued", [False, True])
def test_prompt_block_ends_a_resident_turn_without_a_result(tmp_path: Path, queued: bool) -> None:
    from looper.agents.claude_cli import ResidentClaude, TurnBlocked

    sentinel = "PRIVATE_RESIDENT_PROMPT_SENTINEL"
    event = {"type": "system", "subtype": "informational", "content": (
        "UserPromptSubmit operation blocked by hook:\nRequest Blocked by Security Policy\n\nOriginal prompt: "
        + (f"{sentinel}\nRequirement and injected context\n" * 200)
    )}

    async def run() -> None:
        command = fake_claude(tmp_path / "blocked-claude", (
            "import json, sys\n"
            "message = json.loads(sys.stdin.readline())\n"
            + ("print(json.dumps({'type': 'command_lifecycle', 'state': 'queued', "
               "'command_uuid': message['uuid']}), flush=True)\n" if queued else "") +
            f"print({json.dumps(event)!r}, flush=True)\n"
            "sys.stdin.read()\n"
        ))
        claude = ResidentClaude(label="test")
        seen = []

        async def on_event(event: dict[str, Any]) -> None:
            seen.append(event)

        try:
            await claude.start([command], cwd=str(tmp_path), signature=1)
            with pytest.raises(TurnBlocked) as blocked:
                await asyncio.wait_for(claude.run_turn("hello", on_event), timeout=3)
            assert blocked.value.reason == "Request Blocked by Security Policy"
            assert str(tmp_path) in str(blocked.value)
            assert len(seen) == (2 if queued else 1) and seen[-1]["subtype"] == "informational"
            assert sentinel not in str(blocked.value) + str(seen)
            assert "Original prompt:" not in str(blocked.value) + str(seen)
            assert not claude.started
        finally:
            await claude.stop(kill=True)

    asyncio.run(run())


def test_prompt_block_survives_cancellation_during_process_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents.claude_cli import ResidentClaude, TurnBlocked

    async def run() -> None:
        command = fake_claude(tmp_path / "blocked-claude", (
            "import json, sys\n"
            "sys.stdin.readline()\n"
            "print(json.dumps({'type': 'system', 'subtype': 'informational', 'content': "
            "'UserPromptSubmit operation blocked by hook: policy reason'}), flush=True)\n"
            "sys.stdin.read()\n"
        ))
        cleaning, release = asyncio.Event(), asyncio.Event()
        original = ResidentClaude._stop_process

        async def cleanup(self, *args, **kwargs):
            await original(self, *args, **kwargs)
            cleaning.set()
            await release.wait()

        monkeypatch.setattr(ResidentClaude, "_stop_process", cleanup)
        claude = ResidentClaude(label="test")

        async def on_event(event):
            pass

        await claude.start([command], cwd=str(tmp_path), signature=1)
        task = asyncio.create_task(claude.run_turn("hello", on_event))
        try:
            await asyncio.wait_for(cleaning.wait(), timeout=10)
            task.cancel()  # A turn deadline expires after its terminal outcome was already known.
            release.set()
            with pytest.raises(TurnBlocked, match="policy reason"):
                await task
            assert not claude.started
        finally:
            release.set()
            await claude.stop(kill=True)

    asyncio.run(run())


class TestClaudeRunRecorder:
    @pytest.mark.parametrize("close_from", ["finish", "end_left_open"])
    def test_inherited_failed_autocompact_keeps_request_cost(self, agent_db: Any, close_from: str) -> None:
        from looper.agents.claude_cli import ClaudeRunRecorder, stream_events

        recorder = ClaudeRunRecorder(
            agent_id="consult-usage", task_id=None, command=["claude", "--fork-session"], cwd="/tmp",
            input_text="question", launch=_builtin_launch(access=Access.CONSULT), whole_process=True)
        rows = (Path(__file__).parent / "fixtures/claude_stream/auto_compact.jsonl").read_bytes().splitlines()
        end = next(i for i, row in enumerate(rows) if json.loads(row)["type"] == "result")
        result = json.loads(rows[end])

        async def run() -> None:
            stream = asyncio.StreamReader()
            stream.feed_data(b"\n".join(rows[:end + 1]))
            stream.feed_eof()
            async with recorder:
                async for event in stream_events(stream):
                    await recorder.record(event)
                if close_from == "finish":
                    await recorder.finish(output_text=result["result"], result_event=result)

        asyncio.run(run())
        saved = agent_db.finish_record.await_args.kwargs
        assert saved["compactions"] == []
        assert (saved["input_tokens"], saved["output_tokens"], saved["cache_read_tokens"],
                saved["cache_creation_tokens"]) == (18, 7, 36640, 6703)
        # Only the visible requests, at Haiku's prices (their writes are one-hour ones); never the session's
        # total_cost_usd.
        assert saved["cost_usd"] == pytest.approx((18 + 7 * 5 + 36640 * 0.1 + 6703 * 2.0) / 1_000_000)

    @pytest.mark.parametrize(("prior_event", "cost"), [
        (None, 0.3),
        ({"type": "system", "subtype": "compact_boundary"}, None),
        ({"type": "system", "subtype": "status", "compact_result": "success"}, None),
        ({"type": "system", "subtype": "task_started", "task_type": "local_agent"}, None),
        ({"type": "usage", "usage_complete": False}, None),
    ])
    def test_failed_compaction_clears_only_pending_compaction(
        self, agent_db: Any, prior_event: dict[str, Any] | None, cost: float | None,
    ) -> None:
        from looper.agents.claude_cli import ClaudeRunRecorder
        from looper.agents.run_usage import Usage
        from looper.agents.runtimes.pricing import usage_event

        recorder = ClaudeRunRecorder(
            agent_id="worker-usage", task_id=None, command=["claude", "--resume", "source"], cwd="/tmp",
            input_text="question", launch=_priced_launch(), whole_process=True)

        async def run() -> None:
            async with recorder:
                await recorder.record(usage_event("m-main", Usage(input_tokens=100_000, output_tokens=10_000)))
                if prior_event is not None:
                    await recorder.record(prior_event)
                for _ in range(2):  # Retrying a failed compact does not introduce a hidden summary request.
                    await recorder.record({"type": "system", "subtype": "status", "status": "compacting"})
                    await recorder.record({"type": "system", "subtype": "status", "status": None,
                                           "compact_result": "failed", "compact_error": "too_few_groups"})

        asyncio.run(run())
        assert agent_db.finish_record.await_args.kwargs["cost_usd"] == cost

    @pytest.mark.parametrize("session", ["consult", "--resume", "--continue", "--fork-session"])
    @pytest.mark.parametrize("close_from", ["finish", "end_left_open"])
    @pytest.mark.parametrize("provider_priced", [False, True])
    def test_inherited_compaction_keeps_cost_unknown(
        self, agent_db: Any, session: str, close_from: str, provider_priced: bool,
    ) -> None:
        from dataclasses import replace
        from looper.agents.claude_cli import ClaudeRunRecorder, stream_events

        launch = _priced_launch() if provider_priced else _builtin_launch()
        launch = replace(launch, access=Access.CONSULT if session == "consult" else None)
        recorder = ClaudeRunRecorder(
            agent_id="consult-usage", task_id=None, command=["claude", *([] if launch.consult else [session])],
            cwd="/tmp", input_text="question", launch=launch, whole_process=True)
        rows = (Path(__file__).parent / "fixtures/claude_stream/manual_compact.jsonl").read_bytes().splitlines()
        # The first result belongs to the source session. Replay its compaction and next answer only.
        start = next(i for i, row in enumerate(rows) if json.loads(row)["type"] == "result") + 1
        result = json.loads(rows[-1])

        async def run() -> None:
            stream = asyncio.StreamReader()
            stream.feed_data(b"\n".join(row for row in rows[start:] if json.loads(row).get("subtype") != "status"))
            stream.feed_eof()
            async with recorder:
                async for event in stream_events(stream):
                    await recorder.record(event)
                if close_from == "finish":
                    await recorder.finish(output_text=result["result"], result_event=result)

        asyncio.run(run())
        saved = agent_db.finish_record.await_args.kwargs
        assert saved["compactions"] and saved["input_tokens"] == 10
        assert saved["output_tokens"] == 6 and saved["cache_creation_tokens"] == 2280
        assert saved["cost_usd"] is None

    @pytest.mark.parametrize(("event", "cost"), [
        ({"type": "system", "subtype": "status", "status": "compacting"}, None),
        ({"type": "system", "subtype": "status", "compact_result": "success"}, None),
        ({"type": "system", "subtype": "task_started", "task_type": "local_agent"}, None),
        ({"type": "result", "subtype": "success", "usage_complete": False}, None),
        ({"type": "system", "subtype": "task_started", "task_type": "local_bash"}, 0.3),
    ])
    def test_inherited_result_only_usage_is_not_a_complete_bill(
        self, agent_db: Any, event: dict[str, Any], cost: float | None,
    ) -> None:
        from looper.agents.claude_cli import ClaudeRunRecorder
        from looper.agents.run_usage import Usage
        from looper.agents.runtimes.pricing import usage_event

        recorder = ClaudeRunRecorder(
            agent_id="worker-usage", task_id=None, command=["claude", "--resume", "source"], cwd="/tmp",
            input_text="question", launch=_priced_launch(), whole_process=True)

        async def run() -> None:
            async with recorder:
                await recorder.record(usage_event("m-main", Usage(input_tokens=100_000, output_tokens=10_000)))
                await recorder.record(event)

        asyncio.run(run())
        saved = agent_db.finish_record.await_args.kwargs
        assert saved["input_tokens"] == 100_000 and saved["output_tokens"] == 10_000
        assert saved["cost_usd"] == cost

    @pytest.mark.parametrize("session", ["consult", "resume", "fresh"])
    @pytest.mark.parametrize("close_from", ["finish", "end_left_open"])
    @pytest.mark.parametrize("provider_priced", [False, True])
    @pytest.mark.parametrize("partial", [False, True])
    def test_inherited_sessions_record_only_their_own_requests(
        self, agent_db: Any, tmp_path: Path, session: str, close_from: str, provider_priced: bool, partial: bool,
    ) -> None:
        from dataclasses import replace
        from looper.agents.claude_cli import ClaudeRunRecorder

        launch = _priced_launch() if provider_priced else _builtin_launch()
        launch = replace(launch, access=Access.CONSULT if session == "consult" else None, settings=replace(launch.settings, max_budget_usd=2))
        model = "m-main" if provider_priced else "claude-sonnet-5-5"
        own = {"input_tokens": 100_000, "output_tokens": 10_000,
               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        events = [{"type": "system", "subtype": "init", "model": model, "session_id": "new-session"}]
        # Each request has partial usage, an assistant snapshot, then final usage.
        # Replaying the same message id must not charge it again.
        for message_id in ("request-1", "request-1", "request-2"):
            if not partial:
                events.append({"type": "assistant", "message": {"id": message_id, "model": model, "usage": own}})
                continue
            events += [
                {"type": "stream_event", "event": {"type": "message_start", "message": {
                    "id": message_id, "model": model, "usage": {**own, "output_tokens": 0}}}},
                {"type": "assistant", "message": {"id": message_id, "model": model,
                    "usage": {**own, "output_tokens": 0}, "content": [{"type": "text", "text": "answer"}]}},
                {"type": "stream_event", "event": {"type": "message_delta", "usage": {"output_tokens": 10_000}}},
                {"type": "stream_event", "event": {"type": "message_stop"}},
            ]
        result = {"type": "result", "subtype": "success", "session_id": "new-session", "total_cost_usd": 37,
                  "modelUsage": {model: {"inputTokens": 10_000_000, "outputTokens": 1_000_000,
                                        "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}}
        events.append(result)
        executable = fake_claude(tmp_path / "usage-claude", "import sys\nsys.stdin.readline()\n" +
                                 "\n".join(f"print({json.dumps(event)!r}, flush=True)" for event in events))
        command = [executable, *([] if session == "fresh" else ["--resume", "source-session"]),
                   *(["--fork-session"] if session == "consult" else [])]
        recorder = ClaudeRunRecorder(agent_id="worker-usage", task_id=None, command=command, cwd=str(tmp_path),
                                     input_text="question", launch=launch, whole_process=True)

        async def run() -> None:
            if session == "consult" and close_from == "finish":
                from looper.agents.consult import ConsultService
                from looper.agents.system_prompt import SystemPrompt

                service = ConsultService(room=None, worker_pool=None, runtime_root=tmp_path)
                final, started, timed_out = await service._execute(
                    "task", {"id": "step"}, "consult-usage", command, str(tmp_path),
                    "question", SystemPrompt("consult", {}), launch, 5)
                assert final == result and started and not timed_out
                return
            async with recorder:
                process = await asyncio.create_subprocess_exec(
                    *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                try:
                    await launch.runtime.write_turn(process.stdin, "question")
                    async for event in launch.runtime.parse_process(process, launch=launch):
                        await recorder.record(event)
                    await asyncio.wait_for(process.wait(), 5)
                    assert recorder.cap_stop is None  # own $0.60 is below the $2 cap
                    if close_from == "finish":
                        await recorder.finish(output_text="answer", result_event=result)
                finally:
                    if process.returncode is None:
                        process.kill()
                    await process.wait()

        asyncio.run(asyncio.wait_for(run(), 10))
        saved = agent_db.finish_record.await_args.kwargs
        inherited = session != "fresh"
        assert (saved["input_tokens"], saved["output_tokens"], saved["cache_read_tokens"],
                saved["cache_creation_tokens"]) == ((200_000, 20_000, 0, 0) if inherited else
                                                    (10_000_000, 1_000_000, 0, 0))
        assert saved["cost_usd"] == pytest.approx(0.6 if inherited else (30 if provider_priced else 37))
        assert saved["cost_source"] == ("provider_price" if inherited or provider_priced else "runtime")

    @pytest.mark.parametrize("has_request", [False, True])
    def test_inherited_usage_gaps_are_never_filled_from_session_totals(self, agent_db: Any, has_request: bool) -> None:
        from looper.agents.claude_cli import ClaudeRunRecorder
        from looper.agents.run_usage import Usage
        from looper.agents.runtimes.pricing import usage_event

        recorder = ClaudeRunRecorder(agent_id="consult-usage", task_id=None, command=["claude", "--resume", "source"],
                                     cwd="/tmp", input_text="question", launch=_builtin_launch(access=Access.CONSULT),
                                     whole_process=True)

        async def run() -> None:
            async with recorder:
                if has_request:
                    await recorder.record(usage_event("unknown-model", Usage(input_tokens=12, output_tokens=3)))
                await recorder.finish(output_text="answer", result_event={
                    "type": "result", "subtype": "success", "total_cost_usd": 37,
                    "usage": {"input_tokens": 1_000_000, "output_tokens": 100_000}})

        asyncio.run(run())
        saved = agent_db.finish_record.await_args.kwargs
        assert saved["cost_usd"] is None
        assert (saved["input_tokens"], saved["output_tokens"]) == ((12, 3) if has_request else (None, None))

    def _recorder(self) -> Any:
        from looper.agents.claude_cli import ClaudeRunRecorder

        return ClaudeRunRecorder(
            agent_id="worker-1", task_id="task-1", command=["claude", "--print", "go"],
            cwd="/tmp/proj", input_text="go", launch=_builtin_launch(),
        )

    def test_records_command_events_and_outcome(self, agent_db: Any) -> None:
        recorder = self._recorder()

        async def _run() -> None:
            await recorder.start()
            await recorder.record({"type": "system", "subtype": "init", "model": "claude-x",
                                   "session_id": "s-1", "tools": ["t" * 50] * 100})
            await recorder.record({"type": "stream_event", "event": {"type": "content_block_delta"}})
            await recorder.record({"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}})
            await recorder.finish(output_text="hi", result_event={
                "type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.5,
                "usage": {"input_tokens": 12, "output_tokens": 3},
            })

        asyncio.run(_run())
        start = agent_db.start_record.await_args.kwargs
        launch_record = _builtin_launch().record()
        assert start["metadata"] == {"command": ["claude", "--print", "go"], "cwd": "/tmp/proj",
                                     "project_instructions": [], **launch_record}
        assert (start["agent_id"], start["task_id"], start["input_text"]) == ("worker-1", "task-1", "go")
        appended = [call.args[1][0] for call in agent_db.append_events.await_args_list]
        assert [seq for seq, _ in appended] == [1, 2]  # partial deltas are not stored
        assert appended[0][1]["tools"] == "<100 items>"
        assert appended[1][1]["type"] == "assistant"
        finish = agent_db.finish_record.await_args.kwargs
        assert (finish["status"], finish["output_text"], finish["model"], finish["session_id"]) == (
            "completed", "hi", "claude-x", "s-1")
        assert (finish["input_tokens"], finish["output_tokens"], finish["cost_usd"]) == (12, 3, 0.5)
        assert finish["error"] is None
        assert finish["metadata"] == {"model_reported": "claude-x", "models_reported": ["claude-x"]}

    def test_records_distinct_root_models_in_first_seen_order(self, agent_db: Any) -> None:
        recorder = self._recorder()

        async def run() -> None:
            await recorder.start()
            await recorder.record({"type": "system", "subtype": "init", "parent_tool_use_id": "subagent",
                                   "model": "claude-other"})
            await recorder.record({"type": "system", "subtype": "init", "model": "claude-sonnet"})
            for model in ("claude-haiku", "claude-sonnet"):
                await recorder.record({"type": "assistant", "message": {"model": model, "content": []}})
            await recorder.record({"type": "assistant", "parent_tool_use_id": "subagent",
                                   "message": {"model": "claude-other", "content": []}})
            await recorder.finish(output_text="done", result_event={"type": "result", "subtype": "success"})

        asyncio.run(run())
        metadata = agent_db.finish_record.await_args.kwargs["metadata"]
        assert metadata["model_reported"] == "claude-sonnet"
        assert metadata["models_reported"] == ["claude-sonnet", "claude-haiku"]

    def test_the_calls_a_run_was_refused_and_how_a_turn_was_checked_are_kept(self, agent_db: Any) -> None:
        recorder = self._recorder()
        metadata = {"read_only_check": "compared", "planner_changed_files": ["notes.md"]}

        async def _run() -> None:
            await recorder.annotate(metadata)  # no record yet
            agent_db.add_metadata.assert_not_awaited()
            await recorder.start()
            await recorder.finish(output_text="ok", result_event={
                "type": "result", "subtype": "success", "is_error": False, "permission_denials": [
                    {"tool_name": "Bash", "tool_use_id": "t", "tool_input": {"command": "touch made.txt"}}]})
            await recorder.annotate({})
            agent_db.add_metadata.assert_not_awaited()
            await recorder.annotate(metadata)
            agent_db.add_metadata.assert_awaited_once_with(agent_db.start_record.return_value, metadata)
            agent_db.add_metadata.side_effect = RuntimeError("database pool not initialised")
            await recorder.annotate(metadata)  # a database error never fails the run

        asyncio.run(_run())
        assert agent_db.finish_record.await_args.kwargs["metadata"] == {
            "permission_denials": [{"tool": "Bash", "input": "touch made.txt", "id": "t"}]}

    @pytest.mark.parametrize(
        ("result_event", "error", "expected"),
        [
            ({"type": "result", "subtype": "error_max_turns", "is_error": True}, None, "error_max_turns"),
            (None, None, "no result"),
            ({"type": "result", "subtype": "success"}, "report does not match", "report does not match"),
        ],
    )
    def test_failed_runs_carry_a_reason(self, agent_db: Any, result_event: Any, error: Any, expected: str) -> None:
        recorder = self._recorder()

        async def _run() -> None:
            await recorder.start()
            await recorder.finish(output_text=None, result_event=result_event, error=error)

        asyncio.run(_run())
        finish = agent_db.finish_record.await_args.kwargs
        assert finish["status"] == "failed"
        assert expected in finish["error"]

    def test_database_errors_never_fail_the_run(self, agent_db: Any) -> None:
        agent_db.start_record.side_effect = RuntimeError("database pool not initialised")
        recorder = self._recorder()

        async def _run() -> None:
            await recorder.start()
            await recorder.record({"type": "assistant", "message": {"content": []}})
            await recorder.finish(output_text="x", result_event=None)

        asyncio.run(_run())
        agent_db.append_events.assert_not_awaited()
        agent_db.finish_record.assert_not_awaited()

    @pytest.mark.parametrize(
        ("ends", "priced", "status", "error", "cost"),
        [
            ("cancelled", True, "interrupted", "stopped before it ended", 0.3),
            ("cancelled", False, "interrupted", "stopped before it ended", None),
            ("error", True, "failed", "ValueError: judging failed", 0.3),
            ("finished", True, "completed", None, 0.3),
        ],
    )
    def test_a_run_given_up_before_it_ends_closes_its_record_once_with_what_it_spent(
        self, agent_db: Any, ends: str, priced: bool, status: str, error: str | None, cost: float | None,
    ) -> None:
        """A run Looper stops (a kill, its task or the server stopping) ends ``interrupted``, one it stops following
        after an error ``failed``, with the tokens its requests used and their cost when Looper prices the run; a
        record the run closed itself is not closed again."""
        from looper.agents.claude_cli import ClaudeRunRecorder
        from looper.agents.run_usage import Usage
        from looper.agents.runtimes.pricing import usage_event

        # Unpriced: the built-in launch reports its own runtime bill (price None), as the launchless path did.
        recorder = ClaudeRunRecorder(agent_id="worker-1", task_id="task-1", command=["claude"], cwd="/tmp/proj",
                                     input_text="go", launch=_priced_launch() if priced else _builtin_launch())

        async def _run() -> asyncio.Task[None]:
            requested = asyncio.Event()

            async def run() -> None:
                async with recorder:
                    # $0.20 + $0.10 at the provider's prices
                    await recorder.record(usage_event("m-main", Usage(input_tokens=100_000, output_tokens=10_000)))
                    requested.set()
                    if ends == "finished":
                        await recorder.finish(output_text="done", result_event={
                            "type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.5,
                            "modelUsage": {"m-main": {"inputTokens": 100_000, "outputTokens": 10_000}}})
                    if ends == "cancelled":
                        await asyncio.sleep(60)
                    raise ValueError("judging failed")

            task = asyncio.create_task(run())
            await asyncio.wait_for(requested.wait(), 10)
            if ends == "cancelled":
                task.cancel()
            await asyncio.wait([task])
            return task

        task = asyncio.run(_run())
        assert task.cancelled() if ends == "cancelled" else isinstance(task.exception(), ValueError)
        (call,) = agent_db.finish_record.await_args_list
        finish = call.kwargs
        assert finish["status"] == status
        assert (error in finish["error"]) if error else finish["error"] is None
        assert (finish["input_tokens"], finish["output_tokens"]) == (100_000, 10_000)
        assert finish["cost_usd"] == (pytest.approx(cost) if cost is not None else None)

    def test_a_close_the_database_refuses_is_tried_once_more(self, agent_db: Any) -> None:
        agent_db.finish_record.side_effect = [ConnectionResetError("connection lost"), None]
        recorder = self._recorder()

        async def _run() -> None:
            await recorder.start()
            await recorder.finish(output_text="hi", result_event={"type": "result", "subtype": "success",
                                                                  "is_error": False, "total_cost_usd": 0.5})

        asyncio.run(_run())
        assert [(call.kwargs["status"], call.kwargs["cost_usd"]) for call in agent_db.finish_record.await_args_list] \
            == [("completed", 0.5)] * 2

    def test_a_stop_during_the_close_does_not_cut_the_write_short_and_a_hung_write_is_given_up(
        self, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from looper.agents import claude_cli

        written: list[str] = []

        async def slow_write(record_id: int, **fields: Any) -> None:
            await asyncio.sleep(0.3 if not written else 60)
            written.append(fields["status"])

        agent_db.finish_record.side_effect = slow_write
        monkeypatch.setattr(claude_cli, "CLOSE_TIMEOUT_SEC", 1.0)
        success = {"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.5}

        async def _run() -> tuple[bool, list[str], float]:
            recorder = self._recorder()
            await recorder.start()
            closing = asyncio.create_task(recorder.finish(output_text="hi", result_event=success))
            await asyncio.sleep(0.05)
            closing.cancel()  # the task stops while its record is being closed
            await asyncio.wait([closing])
            await asyncio.sleep(0.5)
            after_cancel = list(written)
            hung = self._recorder()
            await hung.start()
            began = asyncio.get_running_loop().time()
            await hung.finish(output_text=None, result_event=None)  # the database hangs: given up, never raised
            return closing.cancelled(), after_cancel, asyncio.get_running_loop().time() - began

        cancelled, after_cancel, waited = asyncio.run(_run())
        assert cancelled and after_cancel == ["completed"]
        assert 0.9 < waited < 5


@pytest.mark.parametrize("close_from", ["finish", "end_left_open"])
@pytest.mark.usefixtures("current_turn")
def test_manager_releases_its_turn_when_a_record_close_ignores_cancellation(
    close_from: str, tmp_path: Path, agent_db: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import claude_cli
    from tests.test_manager_stop import _manager, _replies, _Session
    from tests.test_manager_new_session import _web

    monkeypatch.setattr(claude_cli, "CLOSE_TIMEOUT_SEC", 0.05)

    async def run() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def hung_write(record_id: int, **fields: Any) -> None:
            if not entered.is_set():
                entered.set()
                while not release.is_set():
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        pass  # A database driver can wait for its connection's cleanup after cancellation.

        async def fail_start() -> None:
            raise RuntimeError("the runtime did not start")

        agent_db.finish_record.side_effect = hung_write
        session = _Session(hold=False, on_start=fail_start if close_from == "end_left_open" else None)
        manager, bus, queue = _manager(tmp_path, session)
        handling = asyncio.create_task(manager._handle(_web("first")))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            done, _ = await asyncio.wait({handling}, timeout=0.5)
            assert handling in done, "closing a record must not keep the Manager turn alive"
            await handling
            assert not manager._turn_lock.locked()
            assert not release.is_set()
            _replies(queue)
            session.on_start = None
            await asyncio.wait_for(manager._handle(_web("next", 1)), 5)
            (reply,) = _replies(queue)
            assert reply["text"] == "好的"
        finally:
            release.set()
            await asyncio.gather(handling, return_exceptions=True)
            await asyncio.gather(*claude_cli._closing, return_exceptions=True)
            await bus.shutdown()

    asyncio.run(run())


def test_heartbeat_counts_partial_deltas_and_is_throttled(agent_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from looper.agents import claude_cli

    clock = iter([0.0, 1.0, 2.0, 15.0, 16.0, 17.0])
    monkeypatch.setattr(claude_cli, "_clock", lambda: next(clock))
    recorder = claude_cli.ClaudeRunRecorder(
        agent_id="worker-1", task_id=None, command=["claude"], cwd="/tmp", input_text="go",
        launch=_builtin_launch(),
    )

    async def _run() -> None:
        await recorder.start()                                   # t=0 (constructor read 0.0)
        delta = {"type": "stream_event", "event": {"type": "content_block_delta"}}
        await recorder.record(delta)                             # t=1 → first heartbeat
        await recorder.record(delta)                             # t=2 → throttled
        await recorder.record(delta)                             # t=15 → heartbeat again

    asyncio.run(_run())
    assert agent_db.touch_record.await_count == 2
    agent_db.append_events.assert_not_awaited()  # deltas keep the run alive but are not stored



def test_thinking_progress_is_one_row_per_thinking_phase(agent_db: Any) -> None:
    from looper.agents.claude_cli import ClaudeRunRecorder

    def thinking(tokens: int) -> dict[str, Any]:
        return {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": tokens}

    recorder = ClaudeRunRecorder(agent_id="worker-1", task_id=None, command=["claude"], cwd="/tmp",
                                 input_text="go", launch=_builtin_launch())

    async def _run() -> None:
        await recorder.start()
        for event in (
            thinking(100), thinking(200), thinking(300),                     # phase 1 → row 1, updated twice
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},  # row 2
            thinking(50), thinking(80),                                       # phase 2 → row 3, updated once
        ):
            await recorder.record(event)

    asyncio.run(_run())
    appended = [call.args[1][0] for call in agent_db.append_events.await_args_list]
    assert [(seq, e.get("subtype") or e["type"]) for seq, e in appended] == [
        (1, "thinking_tokens"), (2, "assistant"), (3, "thinking_tokens"),
    ]
    updates = [(call.args[1], call.args[2]["estimated_tokens"]) for call in agent_db.update_event.await_args_list]
    assert updates == [(1, 200), (1, 300), (3, 80)]


# --- The flags that keep the operator's personal Claude Code configuration out ---


def _settings(args: list[str]) -> dict[str, Any]:
    return json.loads(args[args.index("--settings") + 1])


def _memory_patterns(directory: Path) -> list[str]:
    return [f"{directory}/CLAUDE.md", f"{directory}/.claude/CLAUDE.md", f"{directory}/.claude/rules/**",
            f"{directory}/AGENTS.md", f"{directory}/.claude/AGENTS.md"]


class TestIsolationArgs:
    def test_only_the_project_settings_load_and_no_mcp_server(self, tmp_path: Path) -> None:
        args = isolation_args(tmp_path)
        # User and local settings (with their hooks, plugins, skills, agents and
        # output style) stay out; the project's own settings and CLAUDE.md load.
        assert args[args.index("--setting-sources") + 1] == "project"
        assert "--strict-mcp-config" in args
        assert _settings(args)["autoMemoryEnabled"] is False

    @pytest.mark.parametrize("repository", [True, False])
    def test_memory_files_above_the_repository_are_excluded(self, tmp_path: Path, repository: bool) -> None:
        home = tmp_path / "home"
        repo = home / "repo"
        work = repo / "pkg" / "app"
        work.mkdir(parents=True)
        if repository:
            (repo / ".git").mkdir()

        excludes = _settings(isolation_args(work))["claudeMdExcludes"]

        # Claude Code reads CLAUDE.md, .claude/CLAUDE.md and .claude/rules/ in
        # every directory up to the root, and AGENTS.md where the project has no
        # CLAUDE.md; above the repository they are not the project's (the home
        # directory's .claude/ is the operator's own).
        # Without a repository the work directory is the project.
        project = (repo, repo / "pkg", work) if repository else (work,)
        above = (home, tmp_path, *tmp_path.parents) + (() if repository else (repo, repo / "pkg"))
        for directory in above:
            for pattern in _memory_patterns(directory):
                assert pattern.replace("//", "/") in excludes
        # The project's own memory files load, at its root and below.
        for directory in project:
            for pattern in _memory_patterns(directory):
                assert pattern not in excludes

    def test_the_operators_claude_directory_is_excluded_even_as_the_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        (home / ".git").mkdir(parents=True)  # a home directory kept in git
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
        excludes = _settings(isolation_args(home))["claudeMdExcludes"]
        for directory in (home / ".claude", tmp_path / "config"):
            assert f"{directory}/CLAUDE.md" in excludes and f"{directory}/AGENTS.md" in excludes
            assert f"{directory}/rules/**" in excludes
        assert f"{home}/CLAUDE.md" not in excludes and f"{home}/AGENTS.md" not in excludes

    def test_a_symlinked_work_directory_is_covered_by_both_paths(self, tmp_path: Path) -> None:
        real = tmp_path / "real" / "work"
        real.mkdir(parents=True)
        (tmp_path / "link").symlink_to(tmp_path / "real")
        excludes = _settings(isolation_args(tmp_path / "link" / "work"))["claudeMdExcludes"]
        assert f"{tmp_path / 'link'}/CLAUDE.md" in excludes
        assert f"{(tmp_path / 'real').resolve()}/CLAUDE.md" in excludes

    def test_messages_from_the_operators_other_claude_code_sessions_are_refused(self, tmp_path: Path) -> None:
        # Unset, Claude Code delivers another session's SendMessage when both bypass permissions, as every agent
        # but a Planner does.
        assert _settings(isolation_args(tmp_path))["crossSessionInbound"] == "refuse"


# --- What every agent may do ---

# Flags that would narrow an agent's tools or permissions again.
RESTRICTING_FLAGS = {"--tools", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
                     "--permission-mode"}


class TestPermissionArgs:
    @pytest.mark.parametrize("link_parent", [False, True])
    def test_a_read_only_run_can_read_repo_and_knowledge_through_symlinked_paths(
        self, tmp_path: Path, link_parent: bool,
    ) -> None:
        from looper.agents.claude_cli import read_only_args
        from looper.agents.library import AgentLibrary

        repo = tmp_path / "real" / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / ".git").mkdir()
        (repo / "DESIGN.md").write_text("Repository design\n")
        if link_parent:
            (tmp_path / "alias").symlink_to(repo.parent, target_is_directory=True)
            alias = tmp_path / "alias" / "repo"
        else:
            alias = tmp_path / "alias"
            alias.symlink_to(repo, target_is_directory=True)
        knowledge = tmp_path / "knowledge"
        knowledge.mkdir()
        knowledge_alias = tmp_path / "knowledge-alias"
        knowledge_alias.symlink_to(knowledge, target_is_directory=True)

        args = read_only_args(AgentLibrary(), cwd=alias / "src", add_dirs=(str(knowledge_alias),))
        allowed = set(args[args.index("--allowedTools") + 1].split(","))
        roots = (alias, repo.resolve(), knowledge_alias, knowledge.resolve())
        assert allowed == {*(f"{tool}(/{root.as_posix()}/**)" for root in roots
                             for tool in ("Read", "Glob", "Grep")), "Skill", "WebFetch", "WebSearch"}

    def test_a_read_only_run_cannot_create_a_worktree(self, tmp_path: Path) -> None:
        from looper.agents.claude_cli import read_only_args
        from looper.agents.library import AgentLibrary

        assert "EnterWorktree" in _denied(read_only_args(AgentLibrary(), cwd=tmp_path))

    @pytest.mark.parametrize("role", [AgentType.TASK_MANAGER, AgentType.MANAGER, AgentType.WORKER, AgentType.REVIEWER])
    def test_every_launch_but_a_planners_carries_them_with_and_without_a_library(
        self, tmp_path: Path, role: AgentType | None,
    ) -> None:
        # The agents build their commands from a Launch, so the flags cannot diverge.
        from looper.agents.claude_cli import permission_args
        from looper.agents.library import AgentLibrary

        assert permission_args() == ["--dangerously-skip-permissions"]
        library = AgentLibrary(plugin_dirs=(str(tmp_path / "plugin"),))
        for launch in (_builtin_launch(role=role), _builtin_launch(library=library, role=role)):
            args = launch.args()
            assert args[:len(permission_args())] == permission_args()
            assert args.count("--dangerously-skip-permissions") == 1
            # Only the tools that reach other Claude Code sessions are denied (TestOtherSessions).
            at = args.index("--disallowedTools")
            assert args[at + 1] == "ListAgents"
            assert not RESTRICTING_FLAGS & set(args[:at] + args[at + 2:])
            assert "read_only" not in launch.record()

    def test_a_planner_runs_read_only_with_its_mcp_servers_skills_and_web_reads(self, tmp_path: Path) -> None:
        from looper.agents.library import AgentLibrary, ItemKind, LoadedItem

        library = AgentLibrary(items=(LoadedItem(ItemKind.MCP, "looper", "a" * 64, plugin="", scope="builtin"),
                                      LoadedItem(ItemKind.MCP, "docs", "b" * 64, plugin="", scope="global"),
                                      LoadedItem(ItemKind.SKILL, "deploy", "c" * 64, plugin="personal",
                                                 scope="global")),
                               mcp_config=str(tmp_path / "mcp.json"))
        launch = _builtin_launch(library=library, role=AgentType.PLANNER)
        args = launch.args()
        # Claude Code's default permission mode, pinned against a project's own settings, with no one to answer its
        # prompts, so that what it would ask about is refused; no file-editing tools.
        assert "--dangerously-skip-permissions" not in args
        reads = ",".join(f"{tool}(/{Path.cwd().as_posix()}/**)" for tool in ("Read", "Glob", "Grep"))
        assert args[:8] == ["--permission-mode", "manual", "--permission-prompts", "none",
                            "--disallowedTools", "Bash,Edit,Write,NotebookEdit,EnterWorktree",
                            "--allowedTools", f"{reads},Skill,WebFetch,WebSearch,mcp__looper,mcp__docs"]
        assert launch.record()["read_only"] == "permissions"
        assert _builtin_launch(role=AgentType.PLANNER).args()[6:8] == [
            "--allowedTools", f"{reads},Skill,WebFetch,WebSearch"]

    @pytest.mark.parametrize("resident", [False, True])
    def test_a_planner_can_read_document_paths_without_a_writing_tool(
        self, tmp_path: Path, resident: bool,
    ) -> None:
        from looper.agents.knowledge import AgentKnowledge
        from looper.agents.runtimes import CLAUDE_CODE

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (tmp_path / ".git").mkdir()
        (tmp_path / "DESIGN.md").write_text("Repository design\n")
        (workspace / "DESIGN.md").write_text("Workspace design\n")
        mounts = (tmp_path / "knowledge", tmp_path / "references")
        launch = _builtin_launch(role=AgentType.PLANNER,
                                 knowledge=AgentKnowledge(add_dirs=tuple(str(path) for path in mounts)))
        command = CLAUDE_CODE.resident_command if resident else CLAUDE_CODE.run_command
        args = command("claude", cwd=workspace, prompt_file=workspace / "prompt.md", launch=launch)
        allowed = args[args.index("--allowedTools") + 1].split(",")
        roots = (tmp_path, *mounts)
        assert set(allowed) == {*(f"{tool}(/{root.as_posix()}/**)" for root in roots
                                 for tool in ("Read", "Glob", "Grep")), "Skill", "WebFetch", "WebSearch"}
        assert {"Bash", "Edit", "Write", "NotebookEdit"} <= set(_denied(args))
        assert not set(allowed) & set(_denied(args))
        assert "--dangerously-skip-permissions" not in args

    @pytest.mark.installed
    @pytest.mark.parametrize("repo_name", ["repo", "repo[1]"])
    def test_planner_file_tools_allow_repo_and_knowledge_but_deny_outside_paths(
        self, tmp_path: Path, repo_name: str,
    ) -> None:
        # The installed CLI, with a scripted local provider, performs the permission checks and actual reads.
        # No operator login, configuration or real model is used.
        import os
        import shutil
        import subprocess
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        from looper.agents.knowledge import AgentKnowledge
        from looper.agents.runtimes import CLAUDE_CODE

        executable = shutil.which("claude")
        if not executable:
            pytest.skip("requires the installed Claude Code CLI")
        repo, knowledge, outside, worktree = (tmp_path / name for name in
                                            (repo_name, "knowledge", "repo1", "worktrees/task/step"))
        workspace = repo / "src"
        workspace.mkdir(parents=True)
        (repo / ".git").mkdir()
        knowledge.mkdir()
        outside.mkdir()
        worktree.mkdir(parents=True)
        for directory in (repo, knowledge, outside, worktree):
            (directory / "DESIGN.md").write_text(f"marker-{directory.name}\n")
        (repo / "escape").symlink_to(outside, target_is_directory=True)
        repo_alias, knowledge_alias = tmp_path / f"{repo_name}-alias", tmp_path / "knowledge-alias"
        repo_alias.symlink_to(repo, target_is_directory=True)
        knowledge_alias.symlink_to(knowledge, target_is_directory=True)
        workspace = repo_alias / "src"
        calls, expected = [], {}
        for tool in ("Read", "Glob", "Grep"):
            for name, directory, allowed in (
                ("repo", repo, True), ("knowledge", knowledge, True), ("outside", outside, False),
                ("repo-alias", repo_alias, True), ("knowledge-alias", knowledge_alias, True),
                ("worktree", worktree, True),
                ("traversal", workspace / ".." / ".." / "repo1", False),
                ("symlink", repo / "escape", False),
            ):
                tool_input = {"file_path": str(directory / "DESIGN.md")} if tool == "Read" else {
                    "path": str(directory), "pattern": "*.md" if tool == "Glob" else "marker-"}
                call_id = f"{tool}-{name}"
                calls.append({"type": "tool_use", "id": call_id, "name": tool, "input": tool_input})
                expected[call_id] = allowed
        results: dict[str, Any] = {}
        offered_tools: set[str] = set()

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/count_tokens"):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens":10}')
                    return
                offered_tools.update(tool["name"] for tool in request.get("tools", []))
                for message in request.get("messages", []):
                    for block in message.get("content", []) if isinstance(message.get("content"), list) else []:
                        if block.get("type") == "tool_result" and block.get("tool_use_id") in expected:
                            results[block["tool_use_id"]] = block
                content = [{"type": "text", "text": "Done."}] if results else calls
                stop = "end_turn" if results else "tool_use"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def event(kind: str, **fields: Any) -> None:
                    data = json.dumps({"type": kind, **fields})
                    self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())

                event("message_start", message={"id": "msg-test", "type": "message", "role": "assistant",
                      "model": "claude-sonnet-4-6", "content": [], "stop_reason": None,
                      "usage": {"input_tokens": 10, "output_tokens": 0}})
                for index, block in enumerate(content):
                    initial = {**block, "input": {}} if block["type"] == "tool_use" else {"type": "text", "text": ""}
                    event("content_block_start", index=index, content_block=initial)
                    delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])} \
                        if block["type"] == "tool_use" else {"type": "text_delta", "text": block["text"]}
                    event("content_block_delta", index=index, delta=delta)
                    event("content_block_stop", index=index)
                event("message_delta", delta={"stop_reason": stop}, usage={"output_tokens": 10})
                event("message_stop")

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        thread = threading.Thread(target=server.serve_forever)
        home = tmp_path / "home"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_path),
               "CLAUDE_CONFIG_DIR": str(home / "config"), "ANTHROPIC_API_KEY": "synthetic-test-key",
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        prompt = workspace / "prompt.md"
        prompt.write_text("Check document access.")
        launch = _builtin_launch(role=AgentType.PLANNER, knowledge=AgentKnowledge(add_dirs=(str(knowledge_alias),)),
                                 read_dirs=(str(worktree),))
        command = CLAUDE_CODE.run_command(executable, cwd=workspace, prompt_file=prompt, launch=launch, max_turns=2)
        turn = {"type": "user", "message": {"role": "user", "content": "Check document access."}}
        thread.start()
        try:
            run = subprocess.run(command, input=json.dumps(turn) + "\n", text=True, capture_output=True,
                                 cwd=workspace, env=env, timeout=45)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert run.returncode == 0, run.stderr + run.stdout
        assert {"Read", "Glob", "Grep"} <= offered_tools
        assert "EnterWorktree" not in offered_tools
        assert results.keys() == expected.keys(), run.stdout
        events = [json.loads(line) for line in run.stdout.splitlines()]
        denials = {denial["tool_use_id"] for event in events if event["type"] == "result"
                   for denial in event.get("permission_denials", [])}
        assert denials == {call_id for call_id, allowed in expected.items() if not allowed}
        for call_id, allowed in expected.items():
            assert results[call_id].get("is_error", False) is (not allowed), results[call_id]
            if allowed:
                assert "DESIGN.md" in json.dumps(results[call_id]) or "marker-" in json.dumps(results[call_id])
        assert "marker-repo1" not in json.dumps(results)

    @pytest.mark.parametrize(("server", "rule"), [
        ("looper", "mcp__looper"), ("probe.v2", "mcp__probe_v2"), ("my server+x", "mcp__my_server_x"),
        ("a-b_c9", "mcp__a-b_c9"),
    ])
    def test_an_mcp_servers_rule_names_it_as_claude_code_names_its_tools(self, server: str, rule: str) -> None:
        from looper.agents.claude_cli import mcp_rule

        assert mcp_rule(server) == rule

    def test_a_refused_tool_call_is_read_from_the_result(self) -> None:
        from looper.agents.claude_cli import DENIAL_INPUT_CHARS, permission_denials

        result = {"type": "result", "permission_denials": [
            {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {"command": "echo hi > made.txt",
                                                                        "description": "Create made.txt"}},
            {"tool_name": "mcp__x__write", "tool_use_id": "t2", "tool_input": {"path": "a", "text": "x" * 500}},
            "not a denial",
        ]}
        denials = permission_denials(result)
        assert denials[0] == {"tool": "Bash", "input": "echo hi > made.txt", "id": "t1"}
        assert denials[1]["tool"] == "mcp__x__write" and len(denials[1]["input"]) == DENIAL_INPUT_CHARS
        assert len(denials) == 2
        assert permission_denials({"type": "result"}) == permission_denials(None) == []


# --- The operator's other Claude Code sessions ---


def _teams_launch(role: AgentType | None, *, teams: bool, consult: bool = False) -> Any:
    from dataclasses import replace

    from looper.agents.agent_settings import AgentSettings, Launch
    from looper.agents.profile_registry import builtin_resolved_profile

    return Launch(AgentSettings(profile=replace(builtin_resolved_profile(), agent_teams=teams)), role=role,
                  access=Access.CONSULT if consult else None, use_id=launch_use_id(role))


def _denied(args: list[str]) -> list[str]:
    return [tool for at, arg in enumerate(args) if arg == "--disallowedTools" for tool in args[at + 1].split(",")]


class TestOtherSessions:
    @pytest.mark.parametrize(("role", "teams", "consult", "peer_tools"), [
        (AgentType.TASK_MANAGER, False, False, ["ListAgents", "SendMessage"]),
        (AgentType.TASK_MANAGER, True, False, ["ListAgents"]),
        (AgentType.MANAGER, False, False, ["ListAgents", "SendMessage"]),
        (AgentType.MANAGER, True, False, ["ListAgents"]),
        (AgentType.WORKER, False, False, ["ListAgents", "SendMessage"]),
        (AgentType.WORKER, True, False, ["ListAgents"]),
        (AgentType.REVIEWER, False, False, ["ListAgents", "SendMessage"]),
        (AgentType.REVIEWER, True, False, ["ListAgents"]),
        # A Planner and a consult never have agent teams, whatever the profile says.
        (AgentType.PLANNER, True, False, ["ListAgents", "SendMessage"]),
        (AgentType.WORKER, True, True, ["ListAgents", "SendMessage"]),
    ])
    def test_no_launch_lists_them_and_only_one_with_agent_teams_may_send_a_message(
        self, role: AgentType | None, teams: bool, consult: bool, peer_tools: list[str],
    ) -> None:
        # ListAgents lists every Claude Code session on the machine; SendMessage reaches one by name or socket,
        # and agent teams need it between teammates.
        launch = _teams_launch(role, teams=teams, consult=consult)
        assert launch.agent_teams is (peer_tools == ["ListAgents"])
        assert [tool for tool in _denied(launch.args()) if tool in ("ListAgents", "SendMessage")] == peer_tools

    def test_a_read_only_run_keeps_its_own_denials(self) -> None:
        planner = _teams_launch(AgentType.PLANNER, teams=False)
        consult = _teams_launch(AgentType.WORKER, teams=False, consult=True)
        assert _denied(planner.args()) == ["Bash", "Edit", "Write", "NotebookEdit", "EnterWorktree",
                                          "ListAgents", "SendMessage"]
        assert _denied(consult.args()) == ["Bash", "Edit", "Write", "NotebookEdit", "ListAgents", "SendMessage"]

    @pytest.mark.parametrize("command", ["run", "resident", "consult"])
    @pytest.mark.parametrize("teams", [False, True])
    def test_every_command_refuses_their_messages_and_denies_their_tools(
        self, tmp_path: Path, command: str, teams: bool,
    ) -> None:
        from looper.agents.runtimes import CLAUDE_CODE

        prompt = tmp_path / "prompt.md"
        launch = _teams_launch(AgentType.WORKER, teams=teams, consult=command == "consult")
        if command == "run":
            args = CLAUDE_CODE.run_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
        elif command == "resident":
            args = CLAUDE_CODE.resident_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch)
        else:
            args = CLAUDE_CODE.consult_command("claude", cwd=tmp_path, prompt_file=prompt, launch=launch,
                                               session_id="s1", session_dir=None, fork_dir=tmp_path)
        assert args.count("--settings") == 1
        assert _settings(args)["crossSessionInbound"] == "refuse"
        assert "ListAgents" in _denied(args)
        assert ("SendMessage" in _denied(args)) is not (teams and command != "consult")


def test_the_system_prompt_comes_from_its_file_and_is_read_again_on_resume(tmp_path: Path) -> None:
    path = tmp_path / "abc.md"
    # Without "--system-prompt-snapshot off", a resumed session keeps the
    # prompt of its first request and ignores a changed file.
    assert system_prompt_args(path) == [
        "--append-system-prompt-file", str(path), "--system-prompt-snapshot", "off",
    ]


# --- Turns Claude runs on its own ---
#
# Recorded from Claude Code 2.1.285 (tests/claude_stream_replay.py): after
# background work started in a turn ends, Claude runs a turn of its own and
# writes a result that answers no user message.


class _Observed:
    """An owner's view of one autonomous turn: its events and how it ended."""

    def __init__(self, ended: list[Any], after: Any) -> None:
        self.events: list[dict[str, Any]] = []
        self.after = after  # the tag of the user turn Claude ran before it
        self._ended = ended

    async def event(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    async def end(self, turn: Any) -> None:
        self._ended.append((self, turn))


def _resident_session(
    tmp_path: Path, fixture: str, messages: list[str],
) -> tuple[list[tuple[list[dict[str, Any]], Any]], list[tuple[_Observed, Any]], Any]:
    """Send ``messages`` to a resident stand-in replaying ``fixture``.

    Returns each user turn's events and outcome, each autonomous turn's
    ``_Observed`` and outcome, and the totals after the last result. Each
    message is its own turn's tag.
    """
    from claude_stream_replay import replay_script

    from looper.agents.claude_cli import ResidentClaude

    async def _run() -> Any:
        autonomous: list[tuple[_Observed, Any]] = []

        async def begin(after: Any) -> _Observed:
            return _Observed(autonomous, after)

        claude = ResidentClaude(label="test")
        await claude.start([replay_script(tmp_path, fixture)], cwd=str(tmp_path), signature=1, autonomous=begin)
        turns = []
        for text in messages:
            seen: list[dict[str, Any]] = []

            async def on_event(event: dict[str, Any], seen: list[dict[str, Any]] = seen) -> None:
                seen.append(event)

            turns.append((seen, await claude.run_turn(text, on_event, tag=text)))
        await claude.stop()  # the stand-in has nothing left to write; stop() reads to its end
        return turns, autonomous, claude.totals

    return asyncio.run(_run())


def _kinds(events: list[dict[str, Any]]) -> list[str]:
    return [f"{e['type']}/{e.get('subtype') or e.get('state') or ('replay' if e.get('isReplay') else '')}"
            for e in events]


class TestAutonomousTurns:
    def test_a_message_queued_behind_an_autonomous_turn_starts_when_claude_starts_it(self, tmp_path: Path) -> None:
        turns, autonomous, _ = _resident_session(
            tmp_path, "background_task_race", ["bg 1", "fg 9", "bg 2", "9+1?"],
        )
        assert [turn.result_event["result"] for _, turn in turns] == ["STARTED", "FG-DONE", "STARTED-2", "10"]
        # A notification that came during a turn is part of that turn: Claude answered with it.
        folded = [e for e in turns[1][0] if e.get("isReplay") and e.get("origin")]
        assert len(folded) == 1 and folded[0] not in autonomous[0][0].events
        # The last message was queued while Claude ran a turn of its own; that turn is not the message's.
        ((observed, own),) = autonomous
        events = observed.events
        assert observed.after == "bg 2"  # Claude had not started "9+1?" yet
        assert own.result_event["result"] == "Background task BG-RACE-2 completed."
        assert _kinds(events)[:4] == ["system/background_tasks_changed", "system/task_updated",
                                      "system/task_notification", "system/init"]
        last_events, last = turns[3]
        assert _kinds(last_events)[:3] == ["command_lifecycle/queued", "command_lifecycle/started", "system/init"]
        assert last_events[-1] is last.result_event and last.session_started
        assert not any(e.get("isSynthetic") for e in last_events)
        assert [turn.usage.cost_usd for _, turn in turns] == pytest.approx(
            [0.0119405, 0.0181636 - 0.0119405, 0.0242396 - 0.0181636, 0.0347972 - 0.0317316])
        assert own.usage.cost_usd == pytest.approx(0.0317316 - 0.0242396)

    def test_a_handler_that_fails_never_breaks_the_users_turns(self, tmp_path: Path) -> None:
        from claude_stream_replay import replay_script

        from looper.agents.claude_cli import ResidentClaude

        class Broken:
            async def event(self, event: dict[str, Any]) -> None:
                raise RuntimeError("database down")

            async def end(self, turn: Any) -> None:
                raise RuntimeError("database down")

        async def _run() -> list[Any]:
            async def begin(after: Any) -> Broken:
                return Broken()

            async def on_event(event: dict[str, Any]) -> None:
                return None

            claude = ResidentClaude(label="test")
            await claude.start([replay_script(tmp_path, "background_agent")], cwd=str(tmp_path), signature=1,
                               autonomous=begin)
            turns = [await claude.run_turn(text, on_event) for text in ("start it", "7*6?")]
            await claude.stop()
            return turns

        first, second = asyncio.run(_run())
        assert (first.result_event["result"], second.result_event["result"]) == ("LAUNCHED", "42")
        assert second.usage.cost_usd == pytest.approx(0.03617515 - 0.03359615)

    def test_a_turn_of_its_own_that_stop_cuts_short_ends_without_a_result(self, tmp_path: Path) -> None:
        from looper.agents.claude_cli import ResidentClaude

        fake = fake_claude(
            tmp_path / "claude",
            "import json, sys, time\n"
            "line = json.loads(sys.stdin.readline())\n"
            "def emit(event): print(json.dumps(event), flush=True)\n"
            "for state in ('queued', 'started'):\n"
            "    emit({'type': 'command_lifecycle', 'command_uuid': line['uuid'], 'state': state})\n"
            "emit({'type': 'system', 'subtype': 'init', 'session_id': 's'})\n"
            "emit({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok', 'total_cost_usd': 0.5,\n"
            "      'user_message_uuid': line['uuid']})\n"
            "emit({'type': 'system', 'subtype': 'task_notification', 'status': 'completed'})\n"
            "emit({'type': 'system', 'subtype': 'init', 'session_id': 's'})\n"
            "sys.stdin.read()\n"
            "time.sleep(30)  # still working on its own turn when stopped\n",
        )

        async def _run() -> list[Any]:
            ended: list[Any] = []
            begun = asyncio.Event()

            async def begin(after: Any) -> _Observed:
                begun.set()
                return _Observed(ended, after)

            async def on_event(event: dict[str, Any]) -> None:
                return None

            claude = ResidentClaude(label="test")
            await claude.start([fake], cwd=str(tmp_path), signature=1, autonomous=begin)
            await claude.run_turn("hi", on_event, tag="hi")
            await asyncio.wait_for(begun.wait(), 10)
            await claude.stop(kill=True)
            return ended

        ((observed, own),) = asyncio.run(_run())
        assert own.result_event is None and own.usage.cost_usd is None
        assert [e["subtype"] for e in observed.events] == ["task_notification", "init"]
        assert observed.after == "hi"


def test_detached_recorder_leaves_its_record_running(agent_db, monkeypatch):
    from unittest.mock import AsyncMock
    from looper.agents.claude_cli import ClaudeRunRecorder
    from looper.agents.run_usage import Usage
    from looper.db.llm_records import RecordStatus

    recorder = ClaudeRunRecorder(agent_id='worker-detach', task_id=None, command=['claude'], cwd='/tmp',
                                 input_text='work', launch=_builtin_launch())
    after_run = AsyncMock()
    monkeypatch.setattr(recorder, '_after_run', after_run)

    async def run():
        async with recorder:
            recorder.detach()
            await recorder.finish(output_text=None, result_event=None)
            await recorder.end_left_open(asyncio.CancelledError())
            await recorder._close(RecordStatus.INTERRUPTED, output_text=None, session_id=None,
                                  usage=Usage(), error='must stay open')

    asyncio.run(run())
    agent_db.start_record.assert_awaited_once()
    agent_db.finish_record.assert_not_awaited()
    after_run.assert_not_awaited()
