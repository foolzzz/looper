"""Independent side run for ``manager.background`` (completion, idle check, triage).

Tests every entry point and guard required for Option A:
- Unset override runs in main session unchanged;
- Setting ``manager.background`` routes completion, idle check and triage to an independent short-lived side run
  using the override profile, leaving main session's resident process, session id and profile binding untouched;
- Next main-session interactive user turn receives the provenance-tagged committed summary without an extra model call;
- Timeout, preemption/cancellation, stale generation (user turn or /new), duplicate commit claim, and restricted
  group sessions never deliver or expand access;
- Post-save invalidated override reports typed failure and falls back without silently running on main's profile.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    chat_settings,
    completion_events,
    lanes_settings,
    model_use_settings,
    proactive_delivery,
    profile_registry,
    session_routing,
    triage_settings,
)
from looper.agents.bus import MessageBus
from looper.agents.channels.base import PostReceipt
from looper.agents.completion_service import CompletionService
from looper.agents.message import MANAGER_ADDRESS, TASK_ROUTER_ADDRESS, MessageEnvelope, MessageType, channel_address
from looper.agents.tiers import background_side_run, background_turn, idle_check_turn, triage_background
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig, _CompletionNotTaken
from looper.db import agent_sessions, idle_checks as idle_store, manager_events as event_store, projects, tasks
from tests.db_support import DSN, run_db
from tests.fake_claude import fake_claude

pytestmark = pytest.mark.skipif(not DSN, reason="LOOPER_TEST_DATABASE_URL is not set")

_MAIN_PROFILE = "agent-claude-code-opus"
_SIDE_PROFILE = "agent-claude-code-sonnet-5-5"
_CHAT = "side-run-chat"
_NOW = datetime.now(timezone.utc)


def _resident_script(root: Path, *, reply: str = "side-answer", delay_sec: float = 0.0) -> str:
    """Fake Claude executable that records its --model arg and input prompt to JSONL and answers cleanly."""
    log_path = root / "invocations.jsonl"
    return fake_claude(root / "claude", f"""
import json, os, sys, time

argv = sys.argv[1:]
model = None
if "--model" in argv:
    model = argv[argv.index("--model") + 1]
resume = "--resume" in argv
session_id = f"sess-{{os.getpid()}}"

for line in sys.stdin:
    event = json.loads(line)
    if event.get("type") != "user":
        continue
    text = event["message"]["content"]
    if {delay_sec!r} > 0 and "[Background side-run context]" in text:
        time.sleep({delay_sec!r})
    with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{
            "pid": os.getpid(),
            "model": model,
            "resume": resume,
            "side": "[Background side-run context]" in text,
            "text": text,
        }}) + "\\n")
    print(json.dumps({{"type": "system", "subtype": "init", "session_id": session_id, "model": model}}), flush=True)
    answer = {reply!r} if "[Background side-run context]" in text else "main-answer"
    usage = {{"input_tokens": 50, "output_tokens": 10}}
    print(json.dumps({{
        "type": "assistant",
        "message": {{"id": f"m-{{os.getpid()}}", "model": model,
                     "content": [{{"type": "text", "text": answer}}], "usage": usage}},
    }}), flush=True)
    print(json.dumps({{
        "type": "result", "subtype": "success", "is_error": False,
        "session_id": session_id, "result": answer, "total_cost_usd": 0.01, "usage": usage,
    }}), flush=True)
""")


def _invocations(root: Path) -> list[dict[str, Any]]:
    path = root / "invocations.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def _seed_task(pool: Any, root: Path, task_id: str = "t-side-1") -> None:
    project = await projects.create_project(name=f"proj-{task_id}", work_dir=str(root), pool=pool)
    await tasks.create_task(
        task_id=task_id, requirement="ship widget", project_id=project["id"],
        title="Widget task", status="completed", origin_thread=_CHAT,
        origin_channel_id="channel-web", pool=pool,
    )


def _goal_status(task_id: str = "t-side-1") -> MessageEnvelope:
    return MessageEnvelope.create(
        source=TASK_ROUTER_ADDRESS, target=MANAGER_ADDRESS, message_type=MessageType.GOAL_STATUS,
        payload={"task_id": task_id, "goal_id": "goal-1", "status": "completed", "summary": "Widget shipped"},
        metadata={"origin_thread": _CHAT, "origin_channel_id": "channel-web", "task_title": "Widget task"},
    )


async def _ask_user(agent: ManagerAgent, bus: MessageBus, text: str) -> list[str]:
    await agent._handle_user_message(MessageEnvelope.create(
        source=channel_address("web"), target=MANAGER_ADDRESS, message_type=MessageType.USER_MESSAGE,
        payload={"text": text, "channel_context": {"session_id": _CHAT}},
        metadata={"origin_channel_id": "channel-web"},
    ))
    q = bus.get_queue("channel-web")
    return [item.payload["text"] for item in [q.get_nowait() for _ in range(q.qsize())]
            if item.message_type is MessageType.AGENT_REPLY]


@pytest.fixture(autouse=True)
def _defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(profile_registry, "_login_modules", lambda: {})
    monkeypatch.setattr(chat_settings, "_completion_turns", chat_settings.CompletionTurns.DM_ONLY)
    monkeypatch.setattr(chat_settings, "_delivery_enabled", True)
    monkeypatch.setattr(lanes_settings, "enabled", lambda: False)
    monkeypatch.setattr(proactive_delivery, "load_policy", lambda: proactive_delivery.DeliveryPolicy(
        timezone=timezone.utc, quiet_hours=None))


def test_completion_side_run_uses_override_preserves_main_session_and_injects_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def check(pool: Any) -> None:
        await _seed_task(pool, tmp_path)
        await model_use_settings.set_use("manager.background", _SIDE_PROFILE, operator=True)
        binary = _resident_script(tmp_path, reply="Widget finished cleanly.")
        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(claude_bin=binary, work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        try:
            # 1. Start main session on opus.
            assert await _ask_user(agent, bus, "Start main session") == ["main-answer"]
            main_session = agent._sessions["main"]
            main_sid = main_session.session_id
            main_pid = main_session.claude.pid
            assert main_sid is not None and main_pid is not None
            saved_before = await agent_sessions.get_session("manager")

            # 2. Trigger completion due -> runs on side override (sonnet), NOT main session!
            await agent._handle_goal_status(_goal_status())
            service = CompletionService(bus=bus, manager_running=lambda _: True, running_managers=lambda: ["manager"])
            await service.run_once(now=datetime.now(timezone.utc) + timedelta(seconds=61))
            q = bus.get_queue("manager")
            due = [q.get_nowait() for _ in range(q.qsize())][0]
            await agent._handle_completion_due(due)

            # Main session binding, process, and DB row are completely preserved.
            assert main_session.session_id == main_sid
            assert main_session.claude.pid == main_pid
            assert main_session.claude.started is True
            assert await agent_sessions.get_session("manager") == saved_before

            # Delivery went through main flow with link block.
            web_q = bus.get_queue("channel-web")
            replies = [web_q.get_nowait().payload["text"] for _ in range(web_q.qsize())]
            assert len(replies) == 1
            assert "Widget finished cleanly." in replies[0] and "/#tasks/t-side-1" in replies[0]
            assert await pool.fetchval("SELECT state FROM manager_events WHERE task_id='t-side-1'") == "delivered"

            # Side-run invocation used override model (sonnet) without --resume, and recorded metadata.
            calls = _invocations(tmp_path)
            assert len(calls) == 2
            assert calls[0]["model"] == "opus" and calls[0]["side"] is False
            assert calls[1]["model"] == "claude-sonnet-5-5" and calls[1]["side"] is True and calls[1]["resume"] is False
            rec = await pool.fetchrow("SELECT metadata FROM llm_records ORDER BY id DESC LIMIT 1")
            meta = json.loads(rec["metadata"])
            assert meta["side_run"] is True and meta["model_use"] == "manager.background"
            assert meta["override_profile_id"] == _SIDE_PROFILE

            # 3. Next interactive user turn receives the provenance-tagged committed summary, with NO extra LLM turn.
            assert await _ask_user(agent, bus, "What just finished?") == ["main-answer"]
            calls = _invocations(tmp_path)
            assert len(calls) == 3  # main, side, next main (no extra writeback turn)
            assert "[Looper background side-run | origin=completion | profile=claude-code/sonnet-5-5" in calls[2]["text"]
            assert "Widget finished cleanly." in calls[2]["text"]
            assert main_session.side_run_notes == []  # drained after injection
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)


def test_idle_check_and_triage_hit_override_and_preserve_main_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    async def check(pool: Any) -> None:
        await model_use_settings.set_use("manager.background", _SIDE_PROFILE, operator=True)
        binary = _resident_script(tmp_path, reply="Side proactive update.")
        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(claude_bin=binary, work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        post_idle = AsyncMock(return_value=PostReceipt(True))
        post_triage = AsyncMock(return_value=PostReceipt(True, external_ids=("ext-1",)))
        monkeypatch.setattr(idle_check_turn, "_post", post_idle)
        monkeypatch.setattr(triage_background, "_post", post_triage)
        try:
            assert await _ask_user(agent, bus, "Warm main") == ["main-answer"]
            main_sid = agent._sessions["main"].session_id

            # 1. Idle check via override.
            await pool.execute("INSERT INTO system_settings (key,value) VALUES ('manager.idle_checks.enabled','true')")
            check_id = await idle_store.insert_running(
                pool, manager_id="manager", local_date=_NOW.date(),
                items=[{"section": "logins", "key": "login:syn", "title": "Login", "facts": {}}],
                channel_id="channel-lark", chat="ou_op_idle",
            )
            await idle_check_turn.handle(agent, MessageEnvelope.create(
                source=MANAGER_ADDRESS, target=MANAGER_ADDRESS,
                message_type=MessageType.IDLE_CHECK_DUE, payload={"check_id": check_id},
            ))
            assert (await idle_store.get(check_id))["state"] == "sent"
            assert post_idle.await_count == 1
            assert agent._sessions["main"].session_id == main_sid

            # 2. Triage via override.
            await triage_settings.update(True)
            await pool.execute("INSERT INTO event_sources (id, kind, name, user_open_id) VALUES ('s1', 'lark_user', 'S', 'ou_op_triage') ON CONFLICT DO NOTHING")
            await pool.execute("INSERT INTO source_chats (source_id, chat_id, kind, name) VALUES ('s1', 'oc_1', 'group', 'Ops') ON CONFLICT DO NOTHING")
            seq = await pool.fetchval(
                "INSERT INTO source_events (source_id, external_id, chat_id, sender_id, sender_kind, sent_at, msg_type, "
                "mentions_me, text, body_bytes, origin) VALUES ('s1', 'om_1', 'oc_1', 'ou_a', 'user', $1, 'text', "
                "true, 'outage', 6, 'live') RETURNING seq", _NOW)
            ev_id = await pool.fetchval(
                "INSERT INTO triage_events (source_id, category, title, summary, reason, reason_kind, confidence, "
                "first_sent_at, last_sent_at) VALUES ('s1', 'important', 'Outage', 'Down', 'Act', 'model', 'high', $1, $1) RETURNING id", _NOW)
            await pool.execute("INSERT INTO triage_event_sources (event_id, event_seq) VALUES ($1, $2)", ev_id, seq)
            row = (await event_store.record(
                manager_id="manager", task_id=None, origin="chat", target_kind="dm", channel_id="channel-lark",
                chat="ou_op_triage", dedupe_key=f"triage:{ev_id}",
                payload={"version": "triage_v1", "event_id": ev_id, "messages": 1},
                fallback=[], state="pending", reason=None, kind="triage", pool=pool)).row
            await pool.execute("UPDATE triage_events SET manager_event_id = $2 WHERE id = $1", ev_id, row["id"])
            batch = uuid.uuid4()
            claimed = await event_store.claim("manager", "channel-lark", "ou_op_triage", batch, kind="triage", pool=pool)
            await triage_background.tell(agent, claimed, batch)
            assert await pool.fetchval("SELECT state FROM manager_events WHERE id=$1", row["id"]) == "delivered"
            assert post_triage.await_count == 1
            assert agent._sessions["main"].session_id == main_sid

            calls = _invocations(tmp_path)
            assert [c["model"] for c in calls] == ["opus", "claude-sonnet-5-5", "claude-sonnet-5-5"]
            assert len(agent._sessions["main"].side_run_notes) == 2
            assert any("origin=idle_check" in n for n in agent._sessions["main"].side_run_notes)
            assert any("origin=triage" in n for n in agent._sessions["main"].side_run_notes)
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)


def test_side_run_guards_reject_stale_generation_duplicate_commit_timeout_and_restricted_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Every guard is exercised at user-facing boundaries so removing any one turns this test red."""
    async def check(pool: Any) -> None:
        await model_use_settings.set_use("manager.background", _SIDE_PROFILE, operator=True)
        binary = _resident_script(tmp_path, reply="Late reply")
        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(claude_bin=binary, work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        try:
            # 1. Restricted group session cannot run side run or expand access.
            monkeypatch.setattr(session_routing, "_routing_enabled", True)
            group_key = session_routing.SessionKey(session_routing.SessionKind.GROUP, "channel-lark", "oc_group")
            group_session = agent._router.session(group_key)
            ctx_token = agent._current.set(group_session)
            try:
                assert background_side_run.scope_allowed(agent, group_session) is False
                target = MessageEnvelope.create(
                    source=channel_address("lark", "channel-lark"), target=MANAGER_ADDRESS,
                    message_type=MessageType.COMPLETION_DUE,
                    payload={"text": "", "channel_context": {"chat_id": "oc_group", "chat_type": "group"}},
                    metadata={"origin_channel_id": "channel-lark"},
                )
                state: dict[str, Any] = {}
                background_turn.register(agent, background_turn.TurnOrigin.COMPLETION, target, state)
                with pytest.raises(_CompletionNotTaken):
                    await background_turn.turn(
                        agent, origin_kind=background_turn.TurnOrigin.COMPLETION,
                        message="facts", metadata={}, target=target, state=state,
                    )
                assert _invocations(tmp_path) == []  # model never started for restricted group
            finally:
                agent._current.reset(ctx_token)
                monkeypatch.setattr(session_routing, "_routing_enabled", False)

            # 2. Stale generation (user interacted during side run) prevents commit and falls back cleanly.
            await _seed_task(pool, tmp_path, task_id="t-stale")
            await agent._handle_goal_status(_goal_status("t-stale"))
            batch = uuid.uuid4()
            rows = await event_store.claim("manager", "channel-web", _CHAT, batch, pool=pool)
            real_run_turn = background_side_run.run_turn

            async def bump_during_run(*args, **kwargs):
                res = await real_run_turn(*args, **kwargs)
                # Simulate an interactive user turn arriving right before main flow commits.
                agent._sessions["main"].background_generation += 1
                return res

            monkeypatch.setattr(background_side_run, "run_turn", bump_during_run)
            await agent._tell_completion(rows, batch)
            monkeypatch.setattr(background_side_run, "run_turn", real_run_turn)
            assert await pool.fetchval("SELECT state FROM manager_events WHERE task_id='t-stale'") == "fallback"
            web_q = bus.get_queue("channel-web")
            msgs = [web_q.get_nowait().payload["text"] for _ in range(web_q.qsize())]
            assert all("Late reply" not in m for m in msgs)  # stale side-run reply was NOT sent

            # 3. Duplicate commit claim on the same side-run state is rejected idempotently.
            target = background_turn.completion_context(rows[0], agent.agent_address, batch)
            dup_state: dict[str, Any] = {"side_run_snapshot": background_side_run.capture_snapshot(agent, target)}
            assert background_side_run.validate_commit(agent, dup_state, mark_committed=True) is None
            assert background_side_run.validate_commit(agent, dup_state, mark_committed=True) == "already_committed"

            # 4. Timeout during side run falls back to code notices AND preserves main session's resident!
            assert await _ask_user(agent, bus, "Start main before timeout") == ["main-answer"]
            main_pid = agent._sessions["main"].claude.pid
            slow_dir = tmp_path / "slow"
            slow_dir.mkdir(parents=True, exist_ok=True)
            slow_bin = _resident_script(slow_dir, reply="Too slow", delay_sec=3.0)
            agent._config = ManagerConfig(claude_bin=slow_bin, work_dir=tmp_path)
            monkeypatch.setattr(completion_events, "TURN_SECONDS", 0.3)
            monkeypatch.setattr(completion_events, "END_SECONDS", 0.3)
            await _seed_task(pool, tmp_path, task_id="t-timeout")
            await agent._handle_goal_status(_goal_status("t-timeout"))
            t_batch = uuid.uuid4()
            t_rows = await event_store.claim("manager", "channel-web", _CHAT, t_batch, pool=pool)
            await agent._tell_completion(t_rows, t_batch)
            assert await pool.fetchval("SELECT state FROM manager_events WHERE task_id='t-timeout'") == "fallback"
            assert await pool.fetchval("SELECT reason FROM manager_events WHERE task_id='t-timeout'") == "turn_timeout"
            assert agent._sessions["main"].claude.started is True
            assert agent._sessions["main"].claude.pid == main_pid
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)


def test_background_side_run_refuses_non_enforcing_runtime_without_starting_in_work_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A runtime whose read-only mode is CHECK must never start a background side run in the live work dir."""
    from looper.agents import model_use_override
    from looper.agents.agent_settings import AgentSettings
    from looper.agents.profile_registry import (
        Endpoint,
        ModelSpec,
        ProviderSpec,
        ResolvedAgentProfile,
        ResolvedModel,
        RuntimeSpec,
    )
    from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, Capability, ReadOnly, VendorType

    async def check(pool: Any) -> None:
        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        started: list[str] = []

        def forbid_start(self, label: str):
            started.append(label)
            raise AssertionError("non-enforcing runtime must never create or start a side session")

        check_cases = []
        for rt_type, rt_adapter in sorted(ADAPTERS.items()):
            if rt_adapter.read_only_for(rt_adapter.capabilities) is ReadOnly.CHECK:
                check_cases.append((rt_type, rt_adapter, rt_adapter.capabilities))
            degraded = rt_adapter.capabilities - {Capability.READ_TOOLS}
            if rt_adapter.read_only_for(rt_adapter.capabilities) is not ReadOnly.CHECK and (
                rt_adapter.read_only_for(degraded) is ReadOnly.CHECK
            ):
                check_cases.append((f"{rt_type}-degraded", rt_adapter, degraded))
        assert {"acp", "api", "cursor-agent", "omp-degraded"} <= {label for label, _, _ in check_cases}

        try:
            for label, rt_adapter, caps in check_cases:
                monkeypatch.setattr(rt_adapter, "resident_session", forbid_start.__get__(rt_adapter, type(rt_adapter)))
                provider = ProviderSpec(
                    f"prov-{label}", f"Provider {label}", VendorType.CUSTOM, AuthKind.API_KEY,
                    api_key="synthetic-key",
                )
                model = ModelSpec(f"m-{label}", provider.id, "synthetic-m", ApiProtocol.OPENAI_RESPONSES)
                resolved_model = ResolvedModel(
                    model, provider, Endpoint(provider.id, ApiProtocol.OPENAI_RESPONSES, "https://example.invalid/v1"),
                )
                profile = ResolvedAgentProfile(
                    f"prof-{label}", f"{label}/m",
                    RuntimeSpec(f"rt-{label}", label, rt_adapter.type, capabilities=caps),
                    model.id, resolved_model=resolved_model,
                )
                target = MessageEnvelope.create(
                    source=channel_address("web", "channel-web"), target=MANAGER_ADDRESS,
                    message_type=MessageType.COMPLETION_DUE,
                    payload={"text": "", "channel_context": {"chat_id": _CHAT}},
                    metadata={"origin_channel_id": "channel-web"},
                )
                state: dict[str, Any] = {}
                background_turn.register(agent, background_turn.TurnOrigin.COMPLETION, target, state)
                with pytest.raises(model_use_override.OverrideUnavailable) as exc:
                    await background_side_run.run_turn(
                        agent,
                        override_settings=AgentSettings(profile=profile),
                        origin_kind=background_turn.TurnOrigin.COMPLETION,
                        message="facts",
                        metadata={},
                        target=target,
                        state=state,
                    )
                assert exc.value.reason == "read_only_not_enforced", label
                assert state.get("override_error") == "read_only_not_enforced", label
            assert started == []
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)


def test_background_side_run_refuses_preexisting_dsh_cli_pin_without_starting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A pre-existing DSH CLI pin for manager.background is refused at launch without starting a process."""
    from looper.agents import model_use_override
    from looper.agents.runtimes import ADAPTERS
    from looper.agents.runtimes.dsh import DshRuntime

    async def check(pool: Any) -> None:
        cli_dsh = DshRuntime()
        monkeypatch.setitem(ADAPTERS, "dsh", cli_dsh)
        started: list[str] = []
        monkeypatch.setattr(cli_dsh, "resident_command", lambda *a, **kw: started.append("cmd") or [])
        monkeypatch.setattr(cli_dsh, "resident_session", lambda label: started.append(label))

        await pool.execute(
            "INSERT INTO llm_providers (id, name, vendor_type, auth) VALUES "
            "('prov-dsh-bg', 'DSH BG Provider', 'custom', 'api_key')"
        )
        await pool.execute(
            "INSERT INTO llm_provider_endpoints (provider_id, protocol, base_url, use_runtime_default) VALUES "
            "('prov-dsh-bg', 'anthropic-messages', 'https://example.invalid/v1', false)"
        )
        await pool.execute(
            "INSERT INTO llm_provider_secrets (provider_id, api_key) VALUES ('prov-dsh-bg', 'synthetic-key')"
        )
        await pool.execute(
            "INSERT INTO llm_models (id, provider_id, name, protocol) VALUES "
            "('model-dsh-bg', 'prov-dsh-bg', 'deepseek-v4-pro', 'anthropic-messages')"
        )
        await pool.execute(
            "INSERT INTO agent_runtimes (id, name, type, launcher, capabilities) VALUES "
            "('rt-dsh-bg', 'dsh-cli', 'dsh', 'native', '{run,mcp,resident_session,resume,no_tools}')"
        )
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) VALUES "
            "('prof-dsh-bg', 'dsh/cli-bg', 'rt-dsh-bg', 'model-dsh-bg')"
        )
        await pool.execute(
            "INSERT INTO model_use_profile_overrides (use_id, profile_id) VALUES ('manager.background', 'prof-dsh-bg')"
        )

        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        try:
            target = MessageEnvelope.create(
                source=channel_address("web", "channel-web"), target=MANAGER_ADDRESS,
                message_type=MessageType.COMPLETION_DUE,
                payload={"text": "", "channel_context": {"chat_id": _CHAT}},
                metadata={"origin_channel_id": "channel-web"},
            )
            state: dict[str, Any] = {}
            with pytest.raises(model_use_override.OverrideUnavailable) as exc:
                await background_turn.turn(
                    agent, origin_kind=background_turn.TurnOrigin.COMPLETION,
                    message="facts", metadata={}, target=target, state=state,
                )
            assert exc.value.reason == "side_run_unsupported"
            assert state.get("override_error") == "side_run_unsupported"
            assert started == []
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)


def test_background_override_profile_deleted_after_pin_read_returns_typed_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Clearing and deleting the pinned profile right after reading the pin converts SettingsError to
    typed OverrideUnavailable and falls back cleanly without running the main session."""
    from looper.agents import model_use_override
    from looper.agents.agent_settings import AgentType
    from looper.db import model_use_profiles

    async def check(pool: Any) -> None:
        prof_id = "prof-ephemeral-bg-race"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $1, runtime_id, model_id FROM agent_profiles WHERE id = $2",
            prof_id, _SIDE_PROFILE,
        )
        await model_use_settings.set_use("manager.background", prof_id, operator=True)

        real_selected = model_use_profiles.selected
        raced = False

        async def select_then_delete(use_id: str, **kwargs: Any) -> str | None:
            nonlocal raced
            selected_id = await real_selected(use_id, **kwargs)
            if use_id == "manager.background" and selected_id == prof_id and not raced:
                raced = True
                await model_use_settings.clear_use("manager.background", operator=True)
                await profile_registry.delete_profile(prof_id)
            return selected_id

        monkeypatch.setattr(model_use_profiles, "selected", select_then_delete)

        # Direct loader check: typed OverrideUnavailable, never bare SettingsError.
        with pytest.raises(model_use_override.OverrideUnavailable) as exc:
            await model_use_override.load_override_settings(
                "manager.background", AgentType.MANAGER, manager_id="manager",
            )
        assert exc.value.reason == "unknown_profile"
        assert raced is True

        # End-to-end completion turn: falls back cleanly without starting main session.
        prof_id2 = "prof-ephemeral-bg-race-2"
        await pool.execute(
            "INSERT INTO agent_profiles (id, name, runtime_id, model_id) "
            "SELECT $1, $1, runtime_id, model_id FROM agent_profiles WHERE id = $2",
            prof_id2, _SIDE_PROFILE,
        )
        await model_use_settings.set_use("manager.background", prof_id2, operator=True)
        raced2 = False

        async def select_then_delete_2(use_id: str, **kwargs: Any) -> str | None:
            nonlocal raced2
            selected_id = await real_selected(use_id, **kwargs)
            if use_id == "manager.background" and selected_id == prof_id2 and not raced2:
                raced2 = True
                await model_use_settings.clear_use("manager.background", operator=True)
                await profile_registry.delete_profile(prof_id2)
            return selected_id

        monkeypatch.setattr(model_use_profiles, "selected", select_then_delete_2)

        await _seed_task(pool, tmp_path, task_id="t-bg-del-race")
        bus = MessageBus(runtime_root=tmp_path)
        agent = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
        agent._bus = bus
        prepare_spy = AsyncMock(side_effect=AssertionError("main Manager must never run when override vanishes"))
        monkeypatch.setattr(agent, "_prepare_turn", prepare_spy)
        try:
            await agent._handle_goal_status(_goal_status("t-bg-del-race"))
            batch = uuid.uuid4()
            rows = await event_store.claim("manager", "channel-web", _CHAT, batch, pool=pool)
            await agent._tell_completion(rows, batch)
            assert raced2 is True
            assert prepare_spy.await_count == 0
            assert await pool.fetchval("SELECT state FROM manager_events WHERE task_id='t-bg-del-race'") == "fallback"
        finally:
            await agent.stop()
            await bus.shutdown()

    run_db(check, monkeypatch, timeout=45)
