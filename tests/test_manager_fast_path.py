"""Tests for Operator Chat thinking/tool_start streaming and Manager 4-Cut <50ms hot-turn fast-path."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from looper.agents import (
    api_v1,
    config_revision,
    gate_routing,
    intent_routing,
    ledger_routing,
    manager_persona_context,
    manager_shell_sandbox,
    memory_routing,
    outbound_hook,
    session_visibility,
    untrusted as untrusted_text,
)
from looper.agents.channels.web import WebChannelAdapter
from looper.agents.library import EMPTY_LIBRARY
from looper.agents.message import AgentAddress, MessageEnvelope, MessageType, channel_address, manager_address
from looper.agents.ops.service import MCP_TRANSPORT_ENV, ManagerOps, Platform
from looper.agents.tiers import manager as manager_mod
from looper.agents.tiers.manager import (
    ManagerAgent,
    ManagerConfig,
    _compute_state_delta,
    _is_instant_ack_eligible,
)
from looper.agents.tiers.turn_token import TurnPhase, TurnToken
from datetime import datetime, timezone


def _web_envelope(text: str, *, session_id: str = "web-1", client: dict[str, str] | None = None) -> MessageEnvelope:
    ctx: dict[str, Any] = {"session_id": session_id, "client_message_id": "cm-1"}
    if client is not None:
        ctx["client"] = client
    return MessageEnvelope.create(
        source=channel_address("web", "channel-web"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": ctx},
    )


def _lark_envelope(text: str, *, reply_to: str | None = None) -> MessageEnvelope:
    ctx: dict[str, Any] = {
        "chat_id": "oc_dm_1",
        "chat_type": "p2p",
        "sender_id": "ou_user_1",
        "message_id": "om_1",
    }
    if reply_to:
        ctx["reply_to"] = reply_to
    return MessageEnvelope.create(
        source=AgentAddress("channel", "channel-lark", "lark"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": ctx},
    )


def test_operator_chat_streams_schema_and_web_adapter_events() -> None:
    op = api_v1.find("POST", "/api/v1/operator_chat/reply_events")
    assert op is not None
    events = op.stream_events["x-looper-events"]
    assert "answer.thinking" in events
    assert "agent.tool.start" in events

    schemas = api_v1.document()["components"]["schemas"]
    assert schemas["OperatorChatAnswerThinking"]["properties"] == {"delta": {"type": "string"}}
    assert schemas["OperatorChatAnswerThinking"]["additionalProperties"] is False
    assert set(schemas["OperatorChatAgentToolStart"]["properties"]) == {"tool_use_id", "name", "label"}
    assert schemas["OperatorChatAgentToolStart"]["additionalProperties"] is False

    # WebChannelAdapter converts STATUS_UPDATE thinking_delta & tool_start cleanly
    env_think = MessageEnvelope.create(
        source=manager_address("manager"),
        target=channel_address("web", "channel-web"),
        message_type=MessageType.STATUS_UPDATE,
        payload={"thinking_delta": "Checking logs..."},
    )
    assert WebChannelAdapter._envelope_to_sse_event(env_think) == {
        "kind": "answer.thinking",
        "payload": {"delta": "Checking logs..."},
    }

    env_tool = MessageEnvelope.create(
        source=manager_address("manager"),
        target=channel_address("web", "channel-web"),
        message_type=MessageType.STATUS_UPDATE,
        payload={"tool_start": {"tool_use_id": "tu-1", "name": "looper_tasks", "label": "正在使用工具: looper_tasks"}},
    )
    assert WebChannelAdapter._envelope_to_sse_event(env_tool) == {
        "kind": "agent.tool.start",
        "payload": {"tool_use_id": "tu-1", "name": "looper_tasks", "label": "正在使用工具: looper_tasks"},
    }


def test_cut2_memory_first_zero_db_quick_route_guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Poison every DB entry point; plain chat text MUST return None / NOT_A_REPLY with 0 DB calls!
    boom_pool = Mock(side_effect=AssertionError("DB pool must not be touched on plain chat text"))
    boom_async = AsyncMock(side_effect=AssertionError("DB query must not be called on plain chat text"))

    monkeypatch.setattr(intent_routing, "get_pool", boom_pool)
    monkeypatch.setattr(intent_routing.leads_model, "intents_enabled", boom_async)
    monkeypatch.setattr(memory_routing, "get_pool", boom_pool)
    monkeypatch.setattr(memory_routing.memory_settings, "stored", boom_async)
    monkeypatch.setattr(ledger_routing.ledger, "enabled", boom_async)
    monkeypatch.setattr(gate_routing.db_user_gates, "find_reference", boom_async)
    monkeypatch.setattr(gate_routing.db_user_gates, "get_by_gate_id", boom_async)

    async def _run() -> None:
        mgr = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        mgr._bus = SimpleNamespace()  # type: ignore[assignment]
        mgr.ops = SimpleNamespace(
            platform=SimpleNamespace(task_router=SimpleNamespace(has_planner=lambda _t: False)),
            current_scope=boom_async,
        )  # type: ignore[assignment]
        for env in (_web_envelope("你好，帮我看一下今天的进度"), _lark_envelope("Hello, how are tasks going?")):
            t0 = time.perf_counter()
            assert await intent_routing.route(env, platform=None) is None
            assert memory_routing.matches_quick_syntax(env) is False
            assert await mgr._route_memory(env) is None
            assert await ledger_routing.route(env) is None
            assert (
                await gate_routing.route(
                    env, has_planner=lambda _t: False, bus=None, source=manager_address("manager")  # type: ignore[arg-type]
                )
                is gate_routing.NOT_A_REPLY
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            assert elapsed_ms < 5.0

        # ManagerAgent._route_to_gate and _route_intent also skip _listed() and intents_enabled() on plain text
        assert await mgr._route_to_gate(_web_envelope("plain message")) is gate_routing.NOT_A_REPLY
        assert await mgr._route_intent(_web_envelope("plain message")) is None
        assert boom_async.await_count == 0
        assert boom_pool.call_count == 0

    asyncio.run(_run())


def _lark_bot_envelope(text: str) -> MessageEnvelope:
    ctx: dict[str, Any] = {
        "chat_id": "oc_dm_bot_1",
        "chat_type": "p2p",
        "sender_id": "ou_user_1",
        "message_id": "om_bot_1",
    }
    return MessageEnvelope.create(
        source=AgentAddress("channel", "channel-lark-bot", "lark_bot"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": ctx},
    )


def _telegram_envelope(text: str, *, reply_to_message_id: str | None = None) -> MessageEnvelope:
    ctx: dict[str, Any] = {
        "chat_id": "1001",
        "user_id": "1001",
        "message_id": "tg_1",
    }
    if reply_to_message_id:
        ctx["reply_to_message_id"] = reply_to_message_id
    return MessageEnvelope.create(
        source=AgentAddress("channel", "channel-telegram", "telegram"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": ctx},
    )


def test_cut1_instant_ack_eligibility() -> None:
    assert _is_instant_ack_eligible("帮我查一下任务状态", _web_envelope("帮我查一下任务状态")) is True
    assert _is_instant_ack_eligible("你好", _lark_envelope("你好")) is True
    assert _is_instant_ack_eligible("你好", _lark_bot_envelope("你好")) is True
    assert _is_instant_ack_eligible("hello", _telegram_envelope("hello")) is True
    for cmd in ("/new", "/help", "/stop", "/status", "/todo", "/gates", "/gate 1 hi", "/profile", "/profile 1"):
        assert _is_instant_ack_eligible(cmd, _web_envelope(cmd)) is False
        assert _is_instant_ack_eligible(cmd, _lark_envelope(cmd)) is False
        assert _is_instant_ack_eligible(cmd, _telegram_envelope(cmd)) is False
    for quick in ("G-12 approve", "建 I-42", "驳回 I-42 reason", "撤销 task-abc1", "确认 L-1", "记 M-1"):
        assert _is_instant_ack_eligible(quick, _web_envelope(quick)) is False
        assert _is_instant_ack_eligible(quick, _lark_envelope(quick)) is False
    assert _is_instant_ack_eligible("reply", _lark_envelope("reply", reply_to="om_parent")) is False
    assert _is_instant_ack_eligible("reply", _telegram_envelope("reply", reply_to_message_id="tg_parent")) is False
    assert _is_instant_ack_eligible("你好", _web_envelope("你好", client={"id": "c1"})) is False
    unknown_env = MessageEnvelope.create(
        source=AgentAddress("channel", "channel-other", "other"),
        target=manager_address("manager"),
        message_type=MessageType.USER_MESSAGE,
        payload={"text": "hello", "channel_context": {}},
    )
    assert _is_instant_ack_eligible("hello", unknown_env) is False


def test_cut1_emit_instant_ack_skips_turn_started_on_im_channels(tmp_path: Path) -> None:
    published: list[MessageEnvelope] = []

    class _FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    async def _run() -> None:
        mgr = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        mgr._bus = _FakeBus()  # type: ignore[assignment]
        mgr._claude = SimpleNamespace(can_interrupt=True)  # type: ignore[assignment]

        for env in (_lark_envelope("你好"), _lark_bot_envelope("你好"), _telegram_envelope("hello")):
            published.clear()
            token = TurnToken(
                message_id=env.message_id,
                client_message_id=env.message_id,
                channel=env.source.channel or "lark",
                chat="chat-1",
                received_at=datetime.now(timezone.utc),
                phase=TurnPhase.STARTING,
            )
            sent_turn_started = await mgr._emit_instant_ack(env, token)
            assert sent_turn_started is False
            assert len(published) == 1
            assert published[0].message_type is MessageType.STATUS_UPDATE
            assert published[0].payload == {
                "text": "thinking",
                "delta": False,
                "phase": True,
                "activity": "thinking",
            }

        published.clear()
        web_env = _web_envelope("你好")
        web_token = TurnToken(
            message_id=web_env.message_id,
            client_message_id="cm-1",
            channel="web",
            chat="web-1",
            received_at=datetime.now(timezone.utc),
            phase=TurnPhase.STARTING,
        )
        assert await mgr._emit_instant_ack(web_env, web_token) is True
        assert len(published) == 2
        assert "turn_started" in published[0].payload
        assert published[1].payload["activity"] == "thinking"

    asyncio.run(_run())


def test_cut1_cut3_cut4_hot_turn_fast_path_and_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end ManagerAgent hot-turn verification for:
    - Cut 1: Instant T+0ms turn.started + status_thinking emitted before DB/prep (no duplicates)
    - Cut 3: config_revision snapshot cache -> 0 config/disk/library/prompt work on Turn 2, invalidated on bump;
             HTTP MCP skips external tools_probe
    - Cut 4: <state_delta> hash diff -> 0 chars on unchanged Turn 2, <state_delta> on changed Turn 3
    """
    monkeypatch.setenv(MCP_TRANSPORT_ENV, "http")

    published: list[MessageEnvelope] = []

    class _FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    class _FakePrompt:
        def __init__(self, text: str) -> None:
            self.text = text
            self.sha256 = "promptsha123"
            self.writes = 0

        def write_file(self, root: Path) -> Path:
            self.writes += 1
            p = Path(root) / "prompt-fast.md"
            p.write_text(self.text, encoding="utf-8")
            return p

    fake_prompt = _FakePrompt("System prompt")
    fake_runtime = SimpleNamespace(
        type="claude-code",
        label="Claude Code",
        in_process=False,
        platform_tools_in_process=False,
        tool_hook=False,
        launch_modes=frozenset(),
        image_input=manager_mod.ImageInput.NONE,
        resident_compaction_events=True,
    )
    fake_settings = SimpleNamespace(
        error=None,
        profile_error=None,
        profile_source=manager_mod.Layer.BUILTIN,
        harness=manager_mod.Harness("", manager_mod.Layer.BUILTIN),
        profile=SimpleNamespace(
            id="p-fast",
            runtime=fake_runtime,
            provider=SimpleNamespace(id="prov-1"),
            custom_prompt="",
        ),
        pool_account=None,
    )
    fake_launch = SimpleNamespace(
        runtime=fake_runtime,
        library=EMPTY_LIBRARY,
        shell_sandbox=None,
        tool_hook=None,
        env_sha256="envsha",
        binding_sha256="bindsha",
        llmrec=None,
        profile=fake_settings.profile,
        price=None,
    )

    counts = {
        "load_db_config": 0,
        "load_agent_settings": 0,
        "read_templates": 0,
        "load_installed": 0,
        "library_with_server": 0,
        "outbound_enabled": 0,
        "current_listing": 0,
        "tools_probe": 0,
    }
    sections_value = ["Projects:", "  - alpha (default directory /srv/alpha)", ""]

    mgr = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    mgr._config_cache_enabled = True
    mgr._state_delta_enabled = True
    mgr._bus = _FakeBus()  # type: ignore[assignment]
    mgr._session_loaded = True
    mgr._claude = SimpleNamespace(
        started=True,
        can_interrupt=True,
        shares_bridge=False,
        command=["claude"],
        stale=lambda _sig: False,
    )  # type: ignore[assignment]
    mgr._claude_runtime = fake_runtime  # type: ignore[assignment]
    mgr._sessions["main"].session_id = "sid-hot-1"

    ops = ManagerOps(Platform(bus=mgr._bus, task_router=SimpleNamespace(has_planner=lambda _t: False)), url="http://127.0.0.1:1")

    async def _fake_listing(_turn: Any = None, **_kw: Any) -> list[dict[str, Any]]:
        counts["current_listing"] += 1
        return []

    async def _fake_tools_problem() -> str | None:
        counts["tools_probe"] += 1
        return None

    async def _fake_lib_with_server(lib: Any, _root: Path, **_kw: Any) -> Any:
        counts["library_with_server"] += 1
        return lib

    monkeypatch.setattr(ops, "current_listing", _fake_listing)
    monkeypatch.setattr(ops, "tools_problem", _fake_tools_problem)
    monkeypatch.setattr(ops, "library_with_server", _fake_lib_with_server)
    mgr.ops = ops

    async def _fake_load_db_config() -> None:
        counts["load_db_config"] += 1
        mgr._stable_context = False

    async def _fake_load_settings(**_kw: Any) -> Any:
        counts["load_agent_settings"] += 1
        return fake_settings

    async def _fake_templates() -> list[Any]:
        counts["read_templates"] += 1
        return []

    async def _fake_load_installed(*_a: Any, **_kw: Any) -> Any:
        counts["load_installed"] += 1
        return EMPTY_LIBRARY

    async def _fake_outbound() -> bool:
        counts["outbound_enabled"] += 1
        return False

    async def _fake_sections(_env: Any, **_kw: Any) -> list[str]:
        return list(sections_value)

    async def _fake_identify(_env: Any, _turn: Any) -> None:
        return None

    async def _fake_scope(*_a: Any, **_kw: Any) -> manager_persona_context.Scope:
        return manager_persona_context.Scope.FULL

    async def _fake_false(*_a: Any, **_kw: Any) -> bool:
        return False

    async def _fake_attach(launch: Any, **_kw: Any) -> Any:
        return launch

    monkeypatch.setattr(mgr, "_load_db_config", _fake_load_db_config)
    monkeypatch.setattr(mgr, "_load_agent_settings", _fake_load_settings)
    monkeypatch.setattr(mgr, "_read_templates", _fake_templates)
    monkeypatch.setattr(mgr, "_sections", _fake_sections)
    monkeypatch.setattr(mgr, "_composed_prompt", lambda _s: fake_prompt)
    monkeypatch.setattr(mgr, "_claude_command", lambda pf, _l, resume=False: ["claude", str(pf)])
    monkeypatch.setattr(manager_mod, "load_installed", _fake_load_installed)
    monkeypatch.setattr(manager_mod, "Launch", lambda *_a, **_kw: fake_launch)
    monkeypatch.setattr(outbound_hook, "enabled", _fake_outbound)
    monkeypatch.setattr(manager_mod.llmrec, "attach", _fake_attach)
    monkeypatch.setattr(manager_shell_sandbox, "applies", lambda *_a, **_kw: False)
    monkeypatch.setattr(manager_mod.manager_turn_context, "identify", _fake_identify)
    monkeypatch.setattr(manager_persona_context, "scope", _fake_scope)
    monkeypatch.setattr(untrusted_text, "enabled", _fake_false)
    monkeypatch.setattr(session_visibility, "for_session", lambda *_a, **_kw: None)
    monkeypatch.setattr(manager_mod.session_switch, "profile_switch", lambda *_a, **_kw: None)
    monkeypatch.setattr(manager_mod.manager_budget, "pending", lambda *_a, **_kw: None)
    monkeypatch.setattr(manager_mod.cost_hold_routing, "before_intent", AsyncMock(return_value=None))
    monkeypatch.setattr(ledger_routing, "route", AsyncMock(return_value=None))
    monkeypatch.setattr(memory_routing, "route", AsyncMock(return_value=None))

    async def _run() -> None:
        # Turn 1 (cold cache): populates config cache + records initial sections snapshot
        env1 = _web_envelope("你好，第一轮")
        tok1 = TurnToken(message_id=env1.message_id, client_message_id="cm-1", channel="web", chat="web-1",
                         received_at=datetime.now(timezone.utc), envelope=env1)
        tok1.phase = TurnPhase.PREPARING
        prep1 = await mgr._prepare_turn(tok1, env1)
        mgr._turn_lock.release()
        mgr._lock_owner = None
        if prep1.turn is not None:
            ops.end_turn(prep1.turn)

        # Cut 1: turn.started + thinking emitted immediately; HTTP MCP skipped tools_probe
        assert prep1.turn_started_sent is True
        assert counts["tools_probe"] == 0
        assert any(e.payload.get("turn_started") for e in published)
        assert sum(1 for e in published if e.payload.get("activity") == "thinking") == 1
        assert "Projects:\n  - alpha" in prep1.turn_text
        assert counts["load_db_config"] == 1
        assert fake_prompt.writes == 1
        # Commit Turn 1 sections snapshot (as _converse does on reply)
        mgr._state_turn_ended(prep1.run, seen=True)

        # Turn 2 (hot turn, same config_revision, unchanged sections):
        published.clear()
        env2 = _web_envelope("第二轮热路径")
        tok2 = TurnToken(message_id=env2.message_id, client_message_id="cm-2", channel="web", chat="web-1",
                         received_at=datetime.now(timezone.utc), envelope=env2)
        tok2.phase = TurnPhase.PREPARING
        t0 = time.perf_counter()
        prep2 = await mgr._prepare_turn(tok2, env2)
        hot_ms = (time.perf_counter() - t0) * 1000
        mgr._turn_lock.release()
        mgr._lock_owner = None
        if prep2.turn is not None:
            ops.end_turn(prep2.turn)

        # Cut 3: ZERO extra config/settings/library/prompt/tool-listing work!
        assert hot_ms < 50.0, f"hot turn preparation took {hot_ms:.1f}ms (expected <50ms)"
        assert counts["load_db_config"] == 1
        assert counts["load_agent_settings"] == 1
        assert counts["read_templates"] == 1
        assert counts["load_installed"] == 1
        assert counts["library_with_server"] == 1
        assert counts["outbound_enabled"] == 1
        assert counts["current_listing"] == 1
        assert fake_prompt.writes == 1
        # Cut 4: Unchanged sections -> 0 chars injected!
        assert "Projects:" not in prep2.turn_text
        assert "<state_delta>" not in prep2.turn_text
        assert prep2.turn_text.endswith("第二轮热路径")
        mgr._state_turn_ended(prep2.run, seen=True)

        # Turn 3: sections changed + config_revision bumped -> cache invalidates AND <state_delta> appended!
        sections_value[:] = [
            "Projects:",
            "  - alpha (default directory /srv/alpha)",
            "  - beta (default directory /srv/beta)",
            "",
        ]
        config_revision.bump("test.settings_update")
        env3 = _web_envelope("第三轮变化")
        tok3 = TurnToken(message_id=env3.message_id, client_message_id="cm-3", channel="web", chat="web-1",
                         received_at=datetime.now(timezone.utc), envelope=env3)
        tok3.phase = TurnPhase.PREPARING
        prep3 = await mgr._prepare_turn(tok3, env3)
        mgr._turn_lock.release()
        mgr._lock_owner = None
        if prep3.turn is not None:
            ops.end_turn(prep3.turn)

        assert counts["load_db_config"] == 2
        assert counts["load_agent_settings"] == 2
        assert "<state_delta>" in prep3.turn_text
        assert "+  - beta (default directory /srv/beta)" in prep3.turn_text
        assert prep3.turn_text.index("第三轮变化") < prep3.turn_text.index("<state_delta>")

        # Verify _compute_state_delta helper directly
        assert _compute_state_delta(["Projects:", "  - a", ""], ["Projects:", "  - a", ""]) == ""

    asyncio.run(_run())


def test_manager_converse_forwards_thinking_delta_and_tool_call_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ManagerAgent._converse must forward both Anthropic stream_event and top-level
    thinking_delta / tool_call_start events to WebChannelAdapter SSE events without duplicates."""
    published: list[MessageEnvelope] = []

    class _FakeBus:
        async def publish(self, env: MessageEnvelope) -> None:
            published.append(env)

    class _FakeResident:
        started = True
        can_interrupt = True
        shares_bridge = False
        session_id = "sid-stream-1"
        totals = manager_mod.Usage()

        def stale(self, _sig: Any) -> bool:
            return False

        async def stop(self, **_kw: Any) -> None:
            return None

        async def run_turn(self, _text: str, on_event: Any, **_kw: Any) -> Any:
            events = [
                # Anthropic stream_event thinking_delta
                {
                    "type": "stream_event",
                    "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Step 1..."}},
                },
                # Top-level thinking_delta (e.g. from runtime adapter)
                {"type": "thinking_delta", "delta": "Step 2..."},
                # Anthropic stream_event content_block_start tool_use
                {
                    "type": "stream_event",
                    "event": {
                        "type": "content_block_start",
                        "content_block": {"type": "tool_use", "id": "tu-100", "name": "looper_tasks"},
                    },
                },
                # Top-level tool_call_start
                {"type": "tool_call_start", "tool_use_id": "tu-200", "name": "looper_gates", "label": "Inspecting gates"},
                # Nested stream_event tool_call_start (ACP / Codex steer runtime format)
                {
                    "type": "stream_event",
                    "event": {
                        "type": "tool_call_start",
                        "tool_use_id": "tu-300",
                        "name": "looper_room_post",
                        "label": "Posting to room",
                    },
                },
                # Final assistant message repeating tu-100, tu-300, and thinking (must NOT duplicate)
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "thinking", "thinking": "Step 1...Step 2..."},
                            {"type": "tool_use", "id": "tu-100", "name": "looper_tasks", "input": {}},
                            {"type": "tool_use", "id": "tu-300", "name": "looper_room_post", "input": {}},
                            {"type": "text", "text": "Done!"},
                        ]
                    },
                },
            ]
            for ev in events:
                await on_event(ev)
            return SimpleNamespace(
                result_event={"type": "result", "subtype": "success", "is_error": False, "result": "Done!"},
                usage=manager_mod.Usage(),
                usage_complete=True,
                session_id="sid-stream-1",
                stopped=None,
                prompt_sent=True,
                error=None,
            )

    mgr = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    mgr._config_cache_enabled = True
    mgr._state_delta_enabled = True
    mgr._bus = _FakeBus()  # type: ignore[assignment]
    mgr._claude = _FakeResident()  # type: ignore[assignment]
    mgr._session_loaded = True
    monkeypatch.setattr(mgr, "_save_session_state", AsyncMock())
    monkeypatch.setattr(mgr, "_link_turn_task", AsyncMock())

    env = _web_envelope("Run tools")
    tok = TurnToken(
        message_id=env.message_id,
        client_message_id="cm-stream",
        channel="web",
        chat="web-1",
        received_at=datetime.now(timezone.utc),
        envelope=env,
    )
    tok.phase = TurnPhase.PREPARING
    recorder = SimpleNamespace(
        account=lambda _ev: None,
        persist=AsyncMock(),
        finish=AsyncMock(),
        annotate=AsyncMock(),
        end_left_open=AsyncMock(),
        note_context_compacted=AsyncMock(),
        cap_stop=False,
        run_id="run-stream",
    )
    run = manager_mod.RunState(
        recorder=recorder,  # type: ignore[arg-type]
        command=["claude"],
        state=None,
        state_generation=0,
    )
    fake_launch = SimpleNamespace(
        runtime=SimpleNamespace(
            type="claude-code",
            label="Claude Code",
            in_process=False,
            resident_compaction_events=True,
            tool_hook=False,
            budget_error=lambda _ev: False,
            error_message=lambda _ev: None,
        ),
        profile=SimpleNamespace(id="p-1"),
        llmrec=None,
        tool_hook=None,
    )
    prepared = manager_mod.Prepared(
        envelope=env,
        session=mgr._sessions["main"],
        launch=fake_launch,  # type: ignore[arg-type]
        prompt_file=tmp_path / "p.md",
        signature="sig-1",
        signature_components={},
        turn_text="Run tools",
        run=run,
        turn=None,
        turn_started_sent=True,
    )

    async def _run() -> None:
        answer = await mgr._converse(tok, prepared)
        assert answer == "Done!"

        sse_events = [
            ev
            for e in published
            if (ev := WebChannelAdapter._envelope_to_sse_event(e)) is not None
        ]
        thinking_deltas = [ev["payload"]["delta"] for ev in sse_events if ev["kind"] == "answer.thinking"]
        assert thinking_deltas == ["Step 1...", "Step 2..."]

        tool_starts = [ev["payload"] for ev in sse_events if ev["kind"] == "agent.tool.start"]
        assert len(tool_starts) == 3
        assert tool_starts[0]["tool_use_id"] == "tu-100"
        assert tool_starts[0]["name"] == "looper_tasks"
        assert tool_starts[1] == {"tool_use_id": "tu-200", "name": "looper_gates", "label": "Inspecting gates"}
        assert tool_starts[2] == {"tool_use_id": "tu-300", "name": "looper_room_post", "label": "Posting to room"}

    asyncio.run(_run())
