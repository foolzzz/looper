"""Tests that LiveWorkerPool._build_session offloads synchronous build_live_session work off the event loop."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from looper.agents import live_workers as lw_mod
from looper.agents.agent_settings import AgentSettings
from looper.agents.live_workers import LiveWorkerPool, WorkerSessionSpec
from looper.agents.profile_registry import LegacyProviderSpec as ProviderSpec, RuntimeSpec
from looper.agents.runtimes import ApiProtocol, AuthKind, Capability
from tests.runtime_model_helpers import resolved_profile


def test_build_session_offloads_build_live_session_to_worker_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_live_session (which can walk large repos in workspace_hooks_refusal) must not run on the event loop."""
    pool = LiveWorkerPool(runtime_root=tmp_path)
    profile = resolved_profile(
        "prof-agy",
        "Agy Test",
        RuntimeSpec("rt-agy", "agy", "agy", "/usr/bin/agy", frozenset({Capability.RESUME})),
        ProviderSpec("prov-agy", "Agy", AuthKind.API_KEY, frozenset({ApiProtocol.OPENAI_RESPONSES}), api_key="k"),
        "gemini-test",
    )
    settings = AgentSettings(profile=profile)
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("# test prompt\n", encoding="utf-8")
    spec = WorkerSessionSpec(
        dispatch_id="lw-offload-1",
        task_id="task-offload-1",
        seat_key="worker@1",
        role_kind="work",
        role_key="worker",
        work_dir=str(tmp_path),
        prompt_file=prompt_file,
        prompt_signature="sig-offload",
        profile_id="prof-agy",
        project_id=None,
        resume_session_id=None,
    )

    caller_threads: list[threading.Thread] = []
    sentinel_session = MagicMock()

    def _fake_build_live_session(**kwargs: Any) -> Any:
        caller_threads.append(threading.current_thread())
        return sentinel_session

    monkeypatch.setattr(lw_mod, "build_live_session", _fake_build_live_session)

    async def _run() -> None:
        loop_thread = threading.current_thread()
        session = await pool._build_session(spec, settings_override=settings)
        assert session is sentinel_session
        assert len(caller_threads) == 1
        assert caller_threads[0] is not loop_thread

    asyncio.run(_run())
