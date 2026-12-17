"""Tests for Wave 19 front-desk Secretary latency optimizations:

1. ManagerOps.tools_problem() stale-while-revalidate, startup prewarm deduplication, and error re-check.
2. ManagerAgent._sections() concurrent DB section gathering with byte-identical output order.
3. ManagerAgent.prime_session_warm_standby() warming WarmAcpPool with an exact spec_fingerprint match.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from looper.agents.ops.service import (
    PROBE_KEPT_SECONDS,
    STALE_PROBE_MAX_SECONDS,
    ManagerOps,
    Platform,
)
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.warm_pool import WarmAcpHandle, WarmAcpPool
from looper.agents.tiers.manager import ManagerAgent, ManagerConfig


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_ops(clock: _FakeClock) -> ManagerOps:
    return ManagerOps(Platform(bus=None, task_router=None), url="http://127.0.0.1:8767", clock=clock)


def test_tools_problem_stale_while_revalidate_is_instant_and_refreshes_in_background() -> None:
    clock = _FakeClock(1000.0)
    ops = _make_ops(clock)
    probe_calls = 0

    def slow_probe() -> str | None:
        nonlocal probe_calls
        probe_calls += 1
        time.sleep(0.08)
        return None

    ops._probe = slow_probe  # type: ignore[method-assign]

    async def run() -> None:
        # Cold prewarm populates _working_at; calling tools_problem while prewarm is running joins it once.
        prewarm_task = ops.prewarm_probe()
        t0 = time.monotonic()
        res = await ops.tools_problem(allow_stale=True)
        assert res is None
        assert probe_calls == 1
        await prewarm_task

        # Fresh window (< PROBE_KEPT_SECONDS): 0ms, no new probe.
        clock.advance(PROBE_KEPT_SECONDS - 10)
        assert await ops.tools_problem(allow_stale=True) is None
        assert probe_calls == 1

        # Stale window (PROBE_KEPT_SECONDS <= age < STALE_PROBE_MAX_SECONDS): returns immediately (<30ms)
        # while triggering a single background refresh.
        clock.advance(20)
        t_swr = time.monotonic()
        assert await ops.tools_problem(allow_stale=True) is None
        swr_elapsed = time.monotonic() - t_swr
        assert swr_elapsed < 0.03, f"SWR should not block on slow probe (took {swr_elapsed*1000:.1f}ms)"
        assert ops._probe_task is not None
        await ops._probe_task
        assert probe_calls == 2

        # Beyond STALE_PROBE_MAX_SECONDS: blocks synchronously until probe completes.
        clock.advance(STALE_PROBE_MAX_SECONDS + 5)
        t_expired = time.monotonic()
        assert await ops.tools_problem(allow_stale=True) is None
        assert time.monotonic() - t_expired >= 0.06
        assert probe_calls == 3

        await ops.close_probe()

    asyncio.run(run())


def test_tools_problem_never_masks_background_failure_and_stays_sync_under_pytest_default() -> None:
    clock = _FakeClock(2000.0)
    ops = _make_ops(clock)
    outcomes = [None, "mcp crashed", None]
    calls = 0

    def scripted_probe() -> str | None:
        nonlocal calls
        idx = min(calls, len(outcomes) - 1)
        calls += 1
        return outcomes[idx]

    ops._probe = scripted_probe  # type: ignore[method-assign]

    async def run() -> None:
        # 1. Warm success.
        assert await ops.tools_problem(allow_stale=True) is None
        assert calls == 1

        # 2. Enter stale window -> background probe fails and records _last_probe_problem.
        clock.advance(PROBE_KEPT_SECONDS + 10)
        assert await ops.tools_problem(allow_stale=True) is None
        assert ops._probe_task is not None
        await ops._probe_task
        assert calls == 2
        assert ops._last_probe_problem == "mcp crashed"
        assert ops._working_at is None

        # 3. Next turn MUST probe synchronously (recovers on call 3).
        assert await ops.tools_problem(allow_stale=True) is None
        assert calls == 3
        assert ops._last_probe_problem is None
        assert ops._working_at == clock.now

        # 4. Default allow_stale=None under PYTEST_CURRENT_TEST stays synchronous past PROBE_KEPT_SECONDS.
        clock.advance(PROBE_KEPT_SECONDS + 10)
        outcomes.append("sync detected failure")
        assert await ops.tools_problem() == "sync detected failure"
        assert calls == 4
        await ops.close_probe()

    asyncio.run(run())


def test_sections_runs_db_queries_concurrently_and_preserves_exact_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from looper.agents import manager_persona_context, session_visibility

    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    monkeypatch.setattr(session_visibility, "for_session", lambda *_a, **_kw: None)
    monkeypatch.setattr(manager_persona_context, "section", lambda *_a, **_kw: ["Persona: Secretary", ""])

    async def fake_projects() -> list[str]:
        await asyncio.sleep(0.06)
        return ["Projects: alpha", ""]

    async def fake_templates() -> list[str]:
        await asyncio.sleep(0.06)
        return ["Templates: dev", ""]

    async def fake_workflows() -> list[str]:
        await asyncio.sleep(0.06)
        return ["Workflows: standard", ""]

    async def fake_ready() -> list[str]:
        await asyncio.sleep(0.06)
        return ["Ready tasks: t1", ""]

    async def fake_gates(_env: Any) -> list[str]:
        await asyncio.sleep(0.06)
        return ["Open gates: g1", ""]

    monkeypatch.setattr(manager, "_projects_section", fake_projects)
    monkeypatch.setattr(manager, "_templates_section", fake_templates)
    monkeypatch.setattr(manager, "_workflows_section", fake_workflows)
    monkeypatch.setattr(manager, "_ready_tasks_section", fake_ready)
    monkeypatch.setattr(manager, "_open_gates_section", fake_gates)

    async def run() -> tuple[float, list[str]]:
        t0 = time.monotonic()
        parts = await manager._sections(None, persona_scope=manager_persona_context.Scope.FULL)
        return time.monotonic() - t0, parts

    elapsed, parts = asyncio.run(run())
    # 5 sections * 60ms sequentially would be >= 300ms; gathered concurrently finishes near 60ms.
    assert elapsed < 0.18, f"_sections ran sequentially ({elapsed*1000:.1f}ms)"
    assert parts == [
        "Persona: Secretary", "",
        "Projects: alpha", "",
        "Templates: dev", "",
        "Workflows: standard", "",
        "Ready tasks: t1", "",
        "Open gates: g1", "",
    ]


def test_schedule_prime_session_respects_warm_pool_flag_and_tracks_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)

    async def run() -> None:
        # Default under pytest: warm_pool_enabled() is False -> schedule_prime_session is a no-op.
        monkeypatch.delenv("LOOPER_ACP_WARM_POOL", raising=False)
        assert manager.schedule_prime_session() is None

        # When enabled, schedule_prime_session runs prime_session_warm_standby and cleans up cleanly.
        called: list[str] = []

        async def fake_prime(key: Any = None) -> None:
            called.append("main" if key is None else key.text)

        monkeypatch.setenv("LOOPER_ACP_WARM_POOL", "1")
        monkeypatch.setattr(manager, "prime_session_warm_standby", fake_prime)
        task = manager.schedule_prime_session()
        assert task is not None
        await task
        assert called == ["main"]
        assert not manager._prime_tasks

    asyncio.run(run())


def test_prime_session_warm_standby_populates_pool_without_starting_resident(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify prime_session_warm_standby builds a fresh-session probe and calls prime_warm_standby()
    without flipping self._claude.started."""
    from types import SimpleNamespace
    from looper.agents import manager_shell_sandbox, outbound_hook
    from looper.agents.tiers import manager as manager_mod

    manager = ManagerAgent(config=ManagerConfig(work_dir=tmp_path), runtime_root=tmp_path)
    primed: list[dict[str, Any]] = []

    class _FakeProbe:
        async def start(self, command: list[str], *, cwd: str, signature: Any, env: Any = None, **_kw: Any) -> None:
            primed.append({"command": command, "cwd": cwd, "signature": signature, "env": env})

        async def prime_warm_standby(self) -> None:
            primed.append({"primed": True})
            return None

    fake_runtime = SimpleNamespace(
        type="agy",
        label="Agy",
        tool_hook=False,
        resident_session=lambda _label: _FakeProbe(),
    )
    fake_launch = SimpleNamespace(
        runtime=fake_runtime,
        library=SimpleNamespace(sha256="lib"),
        shell_sandbox=None,
        environment=lambda: {"TEST_ENV": "1"},
    )
    fake_prompt = SimpleNamespace(
        write_file=lambda root: Path(root) / "prompt.txt",
    )

    async def noop_async(*_a: Any, **_kw: Any) -> Any:
        return None

    async def fake_settings(*_a: Any, **_kw: Any) -> Any:
        return SimpleNamespace(error=None, profile_error=None)

    async def fake_attach(launch: Any, **_kw: Any) -> Any:
        return launch

    async def fake_false(*_a: Any, **_kw: Any) -> bool:
        return False

    monkeypatch.setattr(manager, "_load_db_config", noop_async)
    monkeypatch.setattr(manager, "_load_session_state", noop_async)
    monkeypatch.setattr(manager, "_load_agent_settings", fake_settings)
    monkeypatch.setattr(manager, "_read_templates", noop_async)
    monkeypatch.setattr(manager, "_library_with_server", lambda lib: asyncio.sleep(0, result=lib))
    monkeypatch.setattr(manager, "_composed_prompt", lambda _s: fake_prompt)
    monkeypatch.setattr(manager, "_claude_command", lambda pf, _l, resume=False: ["agy", "acp", str(pf), str(resume)])
    monkeypatch.setattr(manager_mod, "load_installed", lambda *_a, **_kw: asyncio.sleep(0, result=SimpleNamespace()))
    monkeypatch.setattr(manager_mod, "Launch", lambda *_a, **_kw: fake_launch)
    monkeypatch.setattr(outbound_hook, "enabled", fake_false)
    monkeypatch.setattr(manager_mod.llmrec, "attach", fake_attach)
    monkeypatch.setattr(manager_shell_sandbox, "applies", lambda *_a, **_kw: False)
    monkeypatch.setattr(manager_shell_sandbox, "start_options", lambda _l: {})

    asyncio.run(manager.prime_session_warm_standby())

    assert manager._claude.started is False
    assert len(primed) == 2
    assert primed[0]["command"] == ["agy", "acp", str(tmp_path / "prompt.txt"), "False"]
    assert primed[0]["cwd"] == str(tmp_path)
    assert primed[1] == {"primed": True}
