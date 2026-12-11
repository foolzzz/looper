"""Runtime-neutral network pause endpoint resolution and task Manager context runtime_type persistence."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import network_pause, scheduler_settings
from looper.agents.runtimes import ADAPTERS, ApiProtocol, AuthKind, Capability
from looper.agents.tiers import task_manager_context


def _launch(runtime_type: str, *, base_url: str = "", auth: AuthKind = AuthKind.OAUTH,
            protocol: ApiProtocol = ApiProtocol.OPENAI_RESPONSES, env: dict[str, str] | None = None,
            provider_env: dict[str, str] | None = None):
    adapter = ADAPTERS[runtime_type]
    provider = SimpleNamespace(
        id=f"prov-{runtime_type}", base_url=base_url, auth=auth,
        protocols=frozenset({protocol}), env=tuple((provider_env or {}).items()),
    )
    resolved = SimpleNamespace(model=SimpleNamespace(protocol=protocol), endpoint=SimpleNamespace(base_url=base_url))
    profile = SimpleNamespace(
        id=f"prof-{runtime_type}", provider=provider, runtime=SimpleNamespace(type=runtime_type),
        resolved_model=resolved,
    )
    settings = SimpleNamespace(env=tuple((env or {}).items()))
    return SimpleNamespace(profile=profile, settings=settings, runtime=adapter, max_budget_usd=None)


@pytest.mark.parametrize(("runtime_type", "auth", "protocol", "expected_host"), [
    ("claude-code", AuthKind.OAUTH, ApiProtocol.ANTHROPIC_MESSAGES, "api.anthropic.com"),
    ("claude-code", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "api.anthropic.com"),
    ("codex", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "chatgpt.com"),
    ("codex", AuthKind.API_KEY, ApiProtocol.OPENAI_RESPONSES, "api.openai.com"),
    ("coco", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "api.trae.ai"),
    ("dsh", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "api.deepseek.com"),
    ("omp", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "api.anthropic.com"),
    ("omp", AuthKind.API_KEY, ApiProtocol.OPENAI_RESPONSES, "api.openai.com"),
    ("pi", AuthKind.API_KEY, ApiProtocol.OPENAI_CHAT, "api.openai.com"),
    ("api", AuthKind.API_KEY, ApiProtocol.ANTHROPIC_MESSAGES, "api.anthropic.com"),
    ("grok", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "api.x.ai"),
    ("cursor-agent", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "api2.cursor.sh"),
    ("agy", AuthKind.OAUTH, ApiProtocol.OPENAI_RESPONSES, "cloudcode-pa.googleapis.com"),
])
def test_network_pause_endpoint_resolves_for_every_runtime(
    runtime_type: str, auth: AuthKind, protocol: ApiProtocol, expected_host: str,
) -> None:
    launch = _launch(runtime_type, auth=auth, protocol=protocol)
    assert network_pause.endpoint(launch) == {"host": expected_host, "port": 443, "tls": True}


def test_network_pause_endpoint_prefers_explicit_base_url_and_env_overrides() -> None:
    custom = _launch("dsh", base_url="http://127.0.0.1:8080/v1", auth=AuthKind.API_KEY)
    assert network_pause.endpoint(custom) == {"host": "127.0.0.1", "port": 8080, "tls": False}

    env_override = _launch("grok", auth=AuthKind.OAUTH, env={"XAI_BASE_URL": "https://proxy.example.invalid:8443"})
    assert network_pause.endpoint(env_override) == {"host": "proxy.example.invalid", "port": 8443, "tls": True}

    # Arbitrary operator-configured ACP commands have no default host unless configured explicitly.
    assert network_pause.endpoint(_launch("acp", auth=AuthKind.OAUTH)) is None
    acp_with_url = _launch("acp", auth=AuthKind.OAUTH, base_url="https://acp.example.invalid")
    assert network_pause.endpoint(acp_with_url) == {"host": "acp.example.invalid", "port": 443, "tls": True}


def test_task_manager_context_persists_dynamic_runtime_type_on_rotation_and_compaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_calls: list[dict] = []

    async def fake_save_session(agent_id, session_id, totals, **kwargs):
        saved_calls.append({"agent_id": agent_id, "session_id": session_id, **kwargs})

    monkeypatch.setattr(task_manager_context.agent_sessions, "save_session", fake_save_session)
    monkeypatch.setattr(task_manager_context.agent_sessions, "save_measurements", AsyncMock())
    monkeypatch.setattr(task_manager_context.llm_records, "add_metadata", AsyncMock())
    monkeypatch.setattr(scheduler_settings, "session_context_max_tokens", AsyncMock(return_value=100))

    async def run() -> None:
        # Rotation path (cost bound exceeded, no compaction capability -> rotates directly).
        pool = SimpleNamespace(fetchrow=AsyncMock(return_value={"context_tokens": 120, "cost_usd": 0.5}))
        monkeypatch.setattr(task_manager_context.connection, "get_pool", lambda: pool)
        resident = SimpleNamespace(started=True, stop=AsyncMock(), command=["dsh"], pid=123, totals=task_manager_context.Usage())
        agent = SimpleNamespace(task_id="t-dsh", mode="direct", resident=resident, session_id="s1",
                                totals=task_manager_context.Usage(), context_rotation_pending=False)
        request = SimpleNamespace(cancel=SimpleNamespace(requested=False), sink=SimpleNamespace(event=AsyncMock()))
        launch = SimpleNamespace(
            max_budget_usd=0.2,
            runtime=SimpleNamespace(type="dsh", capabilities=frozenset()),
            profile=SimpleNamespace(id="prof-dsh", provider=SimpleNamespace(id="prov-dsh")),
        )
        await task_manager_context.maintain(agent, request, SimpleNamespace(work_dir="/tmp"), launch, "prompt", 42)
        assert saved_calls[-1]["runtime_type"] == "dsh"
        assert saved_calls[-1]["pending_handoff"] == "context_bound"

        # Compaction path (runtime with HEADLESS_COMPACTION saves its own runtime_type).
        saved_calls.clear()
        compact_result = SimpleNamespace(
            result_event={"subtype": "success", "is_error": False},
            usage=task_manager_context.Usage(), stopped=None,
        )

        async def fake_run_turn(text, on_event, **kwargs):
            await on_event({"type": "system", "subtype": "compact_boundary",
                            "compact_metadata": {"pre_tokens": 120, "post_tokens": 20}})
            return compact_result

        resident.run_turn = fake_run_turn
        compact_launch = SimpleNamespace(
            max_budget_usd=10.0,
            runtime=SimpleNamespace(type="dsh", capabilities=frozenset({Capability.HEADLESS_COMPACTION})),
            profile=SimpleNamespace(id="prof-dsh", provider=SimpleNamespace(id="prov-dsh")),
        )

        class FakeRecorder:
            record_id = 99

            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def annotate(self, *args, **kwargs):
                pass

            async def record(self, *args, **kwargs):
                pass

            async def finish(self, *args, **kwargs):
                pass

        monkeypatch.setattr(task_manager_context, "ClaudeRunRecorder", FakeRecorder)
        await task_manager_context.maintain(agent, request, SimpleNamespace(work_dir="/tmp"), compact_launch, "prompt", 42)
        assert saved_calls and saved_calls[0]["runtime_type"] == "dsh"

    asyncio.run(run())
