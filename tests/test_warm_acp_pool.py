"""Tests for the bounded warm-standby ACP session pool and instant turn-stage feedback."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from looper.agents import proc_tree
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.agy_channel import AgyChannel
from looper.agents.runtimes.warm_pool import (
    WARM_POOL_ENV,
    WarmAcpHandle,
    WarmAcpPool,
    default_warm_pool,
    spawn_warm_handle,
    spec_fingerprint,
    warm_pool_enabled,
)

FAKE = Path(__file__).with_name("fake_agy_acp.py")


def _executable(tmp_path: Path, scenario: str = "multi_turn", name: str = "fake-acp") -> tuple[str, Path]:
    trace = tmp_path / f"{name}.trace.jsonl"
    script = tmp_path / name
    script.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" --trace "{trace}" --scenario "{scenario}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), trace


def _traced(trace: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()] if trace.exists() else []


def _requests(trace: Path) -> list[dict[str, Any]]:
    return [entry for entry in _traced(trace) if "method" in entry]


def _make_spec(
    executable: str,
    gemini_dir: Path,
    *,
    cwd: str | None = None,
    model: str | None = "test-model-a",
    set_model: bool = True,
    prompt_file: Path | None = None,
    mcp_servers: tuple[Mapping[str, Any], ...] = (),
    read_only: bool = False,
    auto_approve_all: bool = False,
    session_id: str | None = None,
    on_new_session: Any = None,
    on_error_hook: Any = None,
) -> AcpResidentSpec:
    def prepare() -> None:
        (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
        (gemini_dir / "config" / "mcp_config.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")

    return AcpResidentSpec(
        argv=[executable, "acp", "--gemini-dir", str(gemini_dir), "--disable-telemetry"],
        runtime_name="stub",
        executable=executable,
        cwd=cwd,
        session_id=session_id,
        model=model,
        set_model=set_model,
        prompt_file=prompt_file,
        mcp_servers=mcp_servers,
        read_only=read_only,
        auto_approve_all=auto_approve_all,
        prepare=prepare,
        on_new_session=on_new_session,
        on_error_hook=on_error_hook,
    )


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _StubStdin:
    def __init__(self, *, closing: bool = False) -> None:
        self._closing = closing

    def is_closing(self) -> bool:
        return self._closing


class _StubStdout:
    def __init__(self, *, eof: bool = False) -> None:
        self._eof = eof

    def at_eof(self) -> bool:
        return self._eof


class _StubProcess:
    def __init__(self, pid: int, *, returncode: int | None = None, stdin_closing: bool = False) -> None:
        self.pid = pid
        self.returncode = returncode
        self.stdin = _StubStdin(closing=stdin_closing)
        self.stdout = _StubStdout()
        self.stderr = None


def _go(coro: Any) -> Any:
    async def bounded() -> Any:
        async with asyncio.timeout(30):
            return await coro

    return asyncio.run(bounded())


# --- Fingerprinting & toggles ---


def test_spec_fingerprint_is_deterministic_and_sensitive_to_config_changes(tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("initial contract\n", encoding="utf-8")
    gdir = tmp_path / "gdir"

    base = _make_spec(
        "/bin/stub",
        gdir,
        cwd=str(tmp_path),
        model="test-model-a",
        prompt_file=prompt,
        mcp_servers=({"name": "srv", "url": "http://127.0.0.1:9999"},),
    )
    fp_base = spec_fingerprint(base, env={"B": "2", "A": "1"})
    # Reordered env dict produces identical fingerprint.
    assert spec_fingerprint(base, env={"A": "1", "B": "2"}) == fp_base
    # Any change in model, env, mcp_servers, read_only, auto_approve_all, cwd, or argv changes fingerprint.
    assert spec_fingerprint(base, env={"A": "1", "B": "3"}) != fp_base
    assert spec_fingerprint(_make_spec("/bin/stub", gdir, cwd=str(tmp_path), model="test-model-b", prompt_file=prompt,
                                       mcp_servers=base.mcp_servers), env={"A": "1", "B": "2"}) != fp_base
    assert spec_fingerprint(_make_spec("/bin/stub", gdir, cwd=str(tmp_path), model="test-model-a", prompt_file=prompt,
                                       read_only=True, mcp_servers=base.mcp_servers), env={"A": "1", "B": "2"}) != fp_base
    assert spec_fingerprint(_make_spec("/bin/stub", gdir, cwd=str(tmp_path), model="test-model-a", prompt_file=prompt,
                                       auto_approve_all=True, mcp_servers=base.mcp_servers), env={"A": "1", "B": "2"}) != fp_base
    assert spec_fingerprint(_make_spec("/bin/stub", gdir, cwd=str(tmp_path / "other"), model="test-model-a",
                                       prompt_file=prompt, mcp_servers=base.mcp_servers), env={"A": "1", "B": "2"}) != fp_base

    # Updating prompt_file content/mtime invalidates the fingerprint.
    prompt.write_text("updated contract with extra bytes\n", encoding="utf-8")
    st = prompt.stat()
    os.utime(prompt, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert spec_fingerprint(base, env={"A": "1", "B": "2"}) != fp_base


def test_warm_pool_enabled_default_safe_and_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(WARM_POOL_ENV, raising=False)
    # Under pytest, default warm pooling is disabled so unrelated tests never spawn background processes.
    assert warm_pool_enabled() is False
    monkeypatch.setenv(WARM_POOL_ENV, "1")
    assert warm_pool_enabled() is True
    monkeypatch.setenv(WARM_POOL_ENV, "0")
    assert warm_pool_enabled() is False
    monkeypatch.delenv(WARM_POOL_ENV, raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert warm_pool_enabled() is True
    assert default_warm_pool() is default_warm_pool()


# --- Warm hit, handoff latency, instant turn_stage feedback ---


def test_warm_hit_adopts_initialized_handle_without_second_spawn_and_emits_turn_stage(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "multi_turn")
    gdir = tmp_path / "gdir"
    contract = tmp_path / "contract.md"
    contract.write_bytes(b"system contract\n")
    new_sessions: list[str] = []

    spec = _make_spec(
        executable,
        gdir,
        cwd=str(tmp_path),
        model="test-model-a",
        prompt_file=contract,
        on_new_session=new_sessions.append,
    )
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0)
    spawner_calls = 0

    async def spawner(s: AcpResidentSpec) -> WarmAcpHandle:
        nonlocal spawner_calls
        spawner_calls += 1
        return await spawn_warm_handle(s, cwd=str(tmp_path), label="test-warm")

    def parse(_command: list[str]) -> AcpResidentSpec:
        return spec

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=parse,
        warm_pool=pool,
    )

    async def run() -> dict[str, Any]:
        task = pool.prime_in_background(spec, spawner, cwd=str(tmp_path))
        assert task is not None
        # Deduplicated: calling again while priming returns the same task.
        assert pool.prime_in_background(spec, spawner, cwd=str(tmp_path)) is task
        await task
        assert pool.size == 1
        assert spawner_calls == 1
        # Already warm: calling prime again is a no-op.
        assert pool.prime_in_background(spec, spawner, cwd=str(tmp_path)) is None

        warm_pid = next(iter(pool._idle.values())).process.pid
        warm_sid = next(iter(pool._idle.values())).session_id

        events: list[tuple[float, dict[str, Any]]] = []
        turn_start = 0.0

        async def on_event(event: dict[str, Any]) -> None:
            events.append((time.monotonic() - turn_start, event))

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-warm")
        turn_start = time.monotonic()
        t1 = await session.run_turn("hello warm", on_event)
        pid_after_t1 = session.pid
        sid_after_t1 = session.session_id
        t2 = await session.run_turn("second turn", on_event)
        await session.stop()
        await pool.close_all()
        return {
            "t1": t1,
            "t2": t2,
            "warm_pid": warm_pid,
            "warm_sid": warm_sid,
            "pid_after_t1": pid_after_t1,
            "sid_after_t1": sid_after_t1,
            "events": events,
        }

    out = _go(run())
    # Adopted exact pre-warmed pid & session_id without spawning again!
    assert spawner_calls == 1
    assert out["pid_after_t1"] == out["warm_pid"]
    assert out["sid_after_t1"] == out["warm_sid"]
    assert new_sessions == [out["warm_sid"]]

    # Turn 1 still delivers [contract, prompt] (parts=2), turn 2 delivers [prompt] (parts=1).
    assert out["t1"].result_event["result"] == "turn 1 | parts=2 | hello warm"
    assert out["t2"].result_event["result"] == "turn 2 | parts=1 | second turn"

    # Trace proves initialize + session/new + session/set_model ran only ONCE total across warmup + both turns!
    methods = [r["method"] for r in _requests(trace)]
    assert methods == ["initialize", "session/new", "session/set_model", "session/prompt", "session/prompt"]

    # Instant turn-stage feedback arrived well under 50ms on warm handoff.
    stage_events = [
        (dt, ev)
        for dt, ev in out["events"]
        if ev.get("type") == "system" and ev.get("subtype") == "turn_stage"
    ]
    assert len(stage_events) == 2
    first_dt, first_stage = stage_events[0]
    assert first_dt < 0.05, f"warm handoff turn_stage took {first_dt * 1000:.1f}ms (expected <50ms)"
    assert first_stage["stage"] == "prompt_dispatched"
    assert first_stage["warm_standby"] is True
    assert first_stage["session_id"] == out["warm_sid"]
    # Turn 2 on the already-resident session reports warm_standby=False.
    assert stage_events[1][1]["warm_standby"] is False


def test_agy_channel_adopts_warm_handle_and_emits_instant_turn_stage(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "success")
    gdir = tmp_path / "gdir"
    contract = tmp_path / "contract.md"
    contract.write_bytes(b"worker contract\n")
    spec = _make_spec(executable, gdir, cwd=str(tmp_path), model="test-model-a", prompt_file=contract)

    async def run() -> tuple[list[dict[str, Any]], str]:
        handle = await spawn_warm_handle(spec, cwd=str(tmp_path), label="agy-warm")
        channel = AgyChannel(
            handle.process,
            cwd=str(tmp_path),
            prompt_file=contract,
            model="test-model-a",
            warm_handle=handle,
        )
        try:
            await channel.start("solve it")
            events = [event async for event in channel.events()]
            return events, handle.session_id
        finally:
            await proc_tree.end(handle.process, label="agy-warm")

    events, warm_sid = _go(run())
    assert events[0]["type"] == "system" and events[0]["subtype"] == "init"
    assert events[0]["session_id"] == warm_sid and events[0]["warm_standby"] is True
    assert events[1]["type"] == "system" and events[1]["subtype"] == "turn_stage"
    assert events[1]["stage"] == "prompt_dispatched" and events[1]["warm_standby"] is True
    assert events[-1]["type"] == "result" and not events[-1]["is_error"] and events[-1]["result"] == "done"

    methods = [r["method"] for r in _requests(trace)]
    assert methods == ["initialize", "session/new", "session/set_model", "session/prompt"]


def test_agy_channel_refuses_warm_handle_for_resumed_session(tmp_path: Path) -> None:
    stub_handle = WarmAcpHandle(
        process=_StubProcess(12345),  # type: ignore[arg-type]
        session_id="s-warm",
        fingerprint="fp",
        created_at=0.0,
    )
    with pytest.raises(ValueError, match="fresh sessions"):
        AgyChannel(
            stub_handle.process,
            cwd=str(tmp_path),
            prompt_file=None,
            model="test-model-a",
            resume_session_id="saved-1",
            warm_handle=stub_handle,
        )


# --- Spec mismatch & resumed session fallbacks ---


def test_spec_mismatch_misses_cleanly_and_falls_back_to_cold_start(tmp_path: Path) -> None:
    executable, trace = _executable(tmp_path, "multi_turn")
    gdir_a = tmp_path / "gdir-a"
    gdir_b = tmp_path / "gdir-b"
    spec_a = _make_spec(executable, gdir_a, cwd=str(tmp_path), model="test-model-a")
    spec_b = _make_spec(executable, gdir_b, cwd=str(tmp_path), model="test-model-b")
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0)

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=lambda _cmd: spec_b,
        warm_pool=pool,
    )

    async def run() -> dict[str, Any]:
        task = pool.prime_in_background(
            spec_a,
            lambda s: spawn_warm_handle(s, cwd=str(tmp_path), label="warm-a"),
            cwd=str(tmp_path),
        )
        assert task is not None
        await task
        warm_a_pid = next(iter(pool._idle.values())).process.pid

        seen: list[dict[str, Any]] = []

        async def on_event(ev: dict[str, Any]) -> None:
            seen.append(ev)

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-b")
        turn = await session.run_turn("cold fallback", on_event)
        cold_pid = session.pid
        pool_size_after = pool.size
        await session.stop()
        await pool.close_all()
        return {
            "turn": turn,
            "warm_a_pid": warm_a_pid,
            "cold_pid": cold_pid,
            "pool_size_after": pool_size_after,
            "seen": seen,
        }

    out = _go(run())
    assert out["turn"].result_event["result"] == "turn 1 | parts=1 | cold fallback"
    assert out["cold_pid"] != out["warm_a_pid"]
    # Mismatched warm handle for spec_a remains untouched in the pool.
    assert out["pool_size_after"] == 1
    stages = [e for e in out["seen"] if e.get("type") == "system" and e.get("subtype") == "turn_stage"]
    assert len(stages) == 1 and stages[0]["warm_standby"] is False
    # Both warm-a and cold-b initialized independently.
    assert [r["method"] for r in _requests(trace)].count("initialize") == 2


def test_resumed_session_never_adopts_warm_handle(tmp_path: Path) -> None:
    executable, _ = _executable(tmp_path, "multi_turn")
    gdir = tmp_path / "gdir"
    fresh_spec = _make_spec(executable, gdir, cwd=str(tmp_path), model="test-model-a")
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0)

    def parse(command: list[str]) -> AcpResidentSpec:
        sid = command[command.index("--resume") + 1] if "--resume" in command else None
        return _make_spec(executable, gdir, cwd=str(tmp_path), model="test-model-a", session_id=sid)

    session = AcpResidentSession(label="manager", runtime_label="Stub", parse_resident=parse, warm_pool=pool)

    async def run() -> tuple[int | None, int | None, int, str]:
        # First create a persisted session in gdir so session/load succeeds on resume.
        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-initial")
        await session.run_turn("initial", lambda _e: asyncio.sleep(0))
        saved_sid = session.session_id
        assert saved_sid is not None
        await session.stop()

        # Now prime a fresh warm handle in the pool before resuming saved_sid.
        task = pool.prime_in_background(
            fresh_spec,
            lambda s: spawn_warm_handle(s, cwd=str(tmp_path), label="warm-fresh"),
            cwd=str(tmp_path),
        )
        assert task is not None
        await task
        warm_pid = next(iter(pool._idle.values())).process.pid

        await session.start([executable, "acp", "--resume", saved_sid], cwd=str(tmp_path), signature="sig-resume")
        turn = await session.run_turn("continue", lambda _e: asyncio.sleep(0))
        resumed_pid = session.pid
        remaining = pool.size
        await session.stop()
        await pool.close_all()
        assert turn.result_event is not None
        return warm_pid, resumed_pid, remaining, turn.result_event["result"]

    warm_pid, resumed_pid, remaining, result_text = _go(run())
    assert resumed_pid != warm_pid
    assert remaining == 1
    assert "continue" in result_text


# --- Dead subprocess & TTL expiration eviction ---


def test_dead_warm_subprocess_is_evicted_cleanly_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, _ = _executable(tmp_path, "multi_turn")
    gdir = tmp_path / "gdir"
    spec = _make_spec(executable, gdir, cwd=str(tmp_path), model="test-model-a")
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0)

    ended_pids: list[int] = []
    real_end = proc_tree.end

    async def tracked_end(process: Any, *, label: str, known: Any = None) -> None:
        ended_pids.append(process.pid)
        await real_end(process, label=label, known=known)

    monkeypatch.setattr(proc_tree, "end", tracked_end)

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=lambda _cmd: spec,
        warm_pool=pool,
    )

    async def run() -> tuple[int, int | None, str]:
        task = pool.prime_in_background(
            spec,
            lambda s: spawn_warm_handle(s, cwd=str(tmp_path), label="warm-dead"),
            cwd=str(tmp_path),
        )
        assert task is not None
        await task
        handle = next(iter(pool._idle.values()))
        dead_pid = handle.process.pid
        # Kill the idle warm process before acquisition.
        handle.process.kill()
        await handle.process.wait()

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-dead")
        turn = await session.run_turn("recover from dead", lambda _e: asyncio.sleep(0))
        cold_pid = session.pid
        await session.stop()
        await pool.close_all()
        return dead_pid, cold_pid, turn.result_event["result"]

    dead_pid, cold_pid, text = _go(run())
    assert dead_pid in ended_pids
    assert cold_pid is not None and cold_pid != dead_pid
    assert text == "turn 1 | parts=1 | recover from dead"


def test_ttl_expired_warm_handle_is_evicted_cleanly_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, _ = _executable(tmp_path, "multi_turn")
    gdir = tmp_path / "gdir"
    spec = _make_spec(executable, gdir, cwd=str(tmp_path), model="test-model-a")
    clock = _FakeClock(1000.0)
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0, clock=clock)

    ended_pids: list[int] = []
    real_end = proc_tree.end

    async def tracked_end(process: Any, *, label: str, known: Any = None) -> None:
        ended_pids.append(process.pid)
        await real_end(process, label=label, known=known)

    monkeypatch.setattr(proc_tree, "end", tracked_end)

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=lambda _cmd: spec,
        warm_pool=pool,
    )

    async def run() -> tuple[int, int | None, int | None, str]:
        task = pool.prime_in_background(
            spec,
            lambda s: spawn_warm_handle(s, cwd=str(tmp_path), label="warm-ttl", clock=clock),
            cwd=str(tmp_path),
        )
        assert task is not None
        await task
        expired_handle = next(iter(pool._idle.values()))
        expired_pid = expired_handle.process.pid

        # Advance past 600s idle TTL.
        clock.advance(601.0)

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-ttl")
        turn = await session.run_turn("after ttl", lambda _e: asyncio.sleep(0))
        cold_pid = session.pid
        expired_rc = expired_handle.process.returncode
        await session.stop()
        await pool.close_all()
        return expired_pid, expired_rc, cold_pid, turn.result_event["result"]

    expired_pid, expired_rc, cold_pid, text = _go(run())
    assert expired_pid in ended_pids
    assert expired_rc is not None
    assert cold_pid is not None and cold_pid != expired_pid
    assert text == "turn 1 | parts=1 | after ttl"


# --- Global LRU cap (max_total=2) ---


def test_global_lru_cap_evicts_and_terminates_oldest_idle_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(500.0)
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0, clock=clock)
    ended: list[int] = []

    async def fake_end(process: Any, *, label: str, known: Any = None) -> None:
        del label, known
        ended.append(process.pid)
        process.returncode = -15

    monkeypatch.setattr(proc_tree, "end", fake_end)

    spec_1 = _make_spec("/bin/stub", tmp_path / "g1", cwd=str(tmp_path), model="test-model-1")
    spec_2 = _make_spec("/bin/stub", tmp_path / "g2", cwd=str(tmp_path), model="test-model-2")
    spec_3 = _make_spec("/bin/stub", tmp_path / "g3", cwd=str(tmp_path), model="test-model-3")

    async def make_handle(pid: int, sid: str) -> WarmAcpHandle:
        return WarmAcpHandle(
            process=_StubProcess(pid),  # type: ignore[arg-type]
            session_id=sid,
            fingerprint="",
            created_at=clock(),
            label=f"warm-{pid}",
        )

    async def run() -> tuple[WarmAcpHandle | None, WarmAcpHandle | None, WarmAcpHandle | None]:
        t1 = pool.prime_in_background(spec_1, lambda: make_handle(101, "s1"), cwd=str(tmp_path))
        assert t1 is not None
        await t1
        clock.advance(1.0)

        t2 = pool.prime_in_background(spec_2, lambda: make_handle(102, "s2"), cwd=str(tmp_path))
        assert t2 is not None
        await t2
        clock.advance(1.0)
        assert pool.size == 2
        assert ended == []

        # Priming a third distinct spec must evict and terminate oldest (pid 101).
        t3 = pool.prime_in_background(spec_3, lambda: make_handle(103, "s3"), cwd=str(tmp_path))
        assert t3 is not None
        await t3
        assert pool.size == 2
        assert ended == [101]

        h1 = await pool.acquire(spec_1, cwd=str(tmp_path))
        h2 = await pool.acquire(spec_2, cwd=str(tmp_path))
        h3 = await pool.acquire(spec_3, cwd=str(tmp_path))
        return h1, h2, h3

    h1, h2, h3 = _go(run())
    assert h1 is None
    assert h2 is not None and h2.session_id == "s2"
    assert h3 is not None and h3.session_id == "s3"


# --- Failure backoff & recovery ---


def test_background_replenishment_failure_backs_off_without_crashing(tmp_path: Path) -> None:
    clock = _FakeClock(100.0)
    pool = WarmAcpPool(
        max_total=2,
        idle_ttl_seconds=600.0,
        base_backoff_seconds=5.0,
        max_backoff_seconds=20.0,
        clock=clock,
    )
    spec = _make_spec("/bin/stub", tmp_path / "gdir", cwd=str(tmp_path), model="test-model-a")
    fp = spec_fingerprint(spec, cwd=str(tmp_path))
    attempts = 0
    should_fail = True

    async def flaky_spawner(_spec: AcpResidentSpec) -> WarmAcpHandle:
        nonlocal attempts
        attempts += 1
        if should_fail:
            raise RuntimeError("boom during warmup")
        return WarmAcpHandle(
            process=_StubProcess(200 + attempts),  # type: ignore[arg-type]
            session_id=f"s-{attempts}",
            fingerprint=fp,
            created_at=clock(),
        )

    async def run() -> WarmAcpHandle | None:
        nonlocal should_fail
        # Attempt 1 fails -> backs off 5s.
        t1 = pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path))
        assert t1 is not None
        await t1
        assert attempts == 1 and pool.size == 0
        assert pool.backoff_until(fp) == pytest.approx(105.0)

        # Within backoff window -> no task scheduled, no spin-loop.
        assert pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path)) is None
        assert attempts == 1

        # Advance past 5s -> Attempt 2 fails -> backs off 10s (doubled).
        clock.advance(5.0)
        t2 = pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path))
        assert t2 is not None
        await t2
        assert attempts == 2
        assert pool.backoff_until(fp) == pytest.approx(115.0)
        assert pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path)) is None

        # Advance past 10s -> Attempt 3 fails -> capped at max_backoff_seconds (20s).
        clock.advance(10.0)
        t3 = pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path))
        assert t3 is not None
        await t3
        assert attempts == 3
        assert pool.backoff_until(fp) == pytest.approx(135.0)

        # Advance past 20s and recover -> succeeds and clears backoff!
        clock.advance(20.0)
        should_fail = False
        t4 = pool.prime_in_background(spec, flaky_spawner, cwd=str(tmp_path))
        assert t4 is not None
        await t4
        assert attempts == 4 and pool.size == 1 and pool.backoff_until(fp) is None
        return await pool.acquire(spec, cwd=str(tmp_path))

    handle = _go(run())
    assert handle is not None and handle.session_id == "s-4"


# --- Invalidate & close_all ---


def test_close_all_terminates_idle_handles_and_cancels_inflight_warm_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1000.0)
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0, clock=clock)
    ended: list[int] = []

    async def fake_end(process: Any, *, label: str, known: Any = None) -> None:
        del label, known
        ended.append(process.pid)
        process.returncode = -15

    monkeypatch.setattr(proc_tree, "end", fake_end)

    spec_idle = _make_spec("/bin/stub", tmp_path / "g1", cwd=str(tmp_path), model="test-model-1")
    spec_inflight = _make_spec("/bin/stub", tmp_path / "g2", cwd=str(tmp_path), model="test-model-2")
    started_inflight = asyncio.Event()
    cancelled_inflight = False

    async def slow_spawner(_spec: AcpResidentSpec) -> WarmAcpHandle:
        nonlocal cancelled_inflight
        started_inflight.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_inflight = True
            raise
        raise AssertionError("unreachable")

    async def run() -> int:
        t1 = pool.prime_in_background(
            spec_idle,
            lambda: asyncio.sleep(
                0,
                result=WarmAcpHandle(
                    process=_StubProcess(301),  # type: ignore[arg-type]
                    session_id="s-idle",
                    fingerprint="",
                    created_at=clock(),
                ),
            ),
            cwd=str(tmp_path),
        )
        assert t1 is not None
        await t1
        assert pool.size == 1

        t2 = pool.prime_in_background(spec_inflight, slow_spawner, cwd=str(tmp_path))
        assert t2 is not None
        await started_inflight.wait()
        assert pool.pending_count == 1

        evicted = await pool.close_all()
        assert pool.size == 0
        assert pool.pending_count == 0
        return evicted

    evicted = _go(run())
    assert evicted == 1
    assert ended == [301]
    assert cancelled_inflight is True


def test_invalidate_single_fingerprint_leaves_other_idle_handles_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeClock(1000.0)
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0, clock=clock)
    ended: list[int] = []

    async def fake_end(process: Any, *, label: str, known: Any = None) -> None:
        del label, known
        ended.append(process.pid)
        process.returncode = -15

    monkeypatch.setattr(proc_tree, "end", fake_end)

    spec_1 = _make_spec("/bin/stub", tmp_path / "g1", cwd=str(tmp_path), model="test-model-1")
    spec_2 = _make_spec("/bin/stub", tmp_path / "g2", cwd=str(tmp_path), model="test-model-2")
    fp_1 = spec_fingerprint(spec_1, cwd=str(tmp_path))

    async def make_handle(pid: int, sid: str) -> WarmAcpHandle:
        return WarmAcpHandle(
            process=_StubProcess(pid),  # type: ignore[arg-type]
            session_id=sid,
            fingerprint="",
            created_at=clock(),
        )

    async def run() -> tuple[WarmAcpHandle | None, WarmAcpHandle | None]:
        t1 = pool.prime_in_background(spec_1, lambda: make_handle(401, "s1"), cwd=str(tmp_path))
        t2 = pool.prime_in_background(spec_2, lambda: make_handle(402, "s2"), cwd=str(tmp_path))
        assert t1 is not None and t2 is not None
        await asyncio.gather(t1, t2)
        assert await pool.invalidate(fp_1) == 1
        assert ended == [401]
        assert pool.size == 1
        return await pool.acquire(spec_1, cwd=str(tmp_path)), await pool.acquire(spec_2, cwd=str(tmp_path))

    h1, h2 = _go(run())
    assert h1 is None
    assert h2 is not None and h2.session_id == "s2"


def test_login_required_failure_invalidates_warm_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    executable, _ = _executable(tmp_path, "auth_error")
    gdir = tmp_path / "gdir"
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=600.0)
    ended: list[int] = []

    async def fake_end(process: Any, *, label: str, known: Any = None) -> None:
        del label, known
        ended.append(process.pid)
        process.returncode = -15

    other_spec = _make_spec("/bin/other", tmp_path / "other", cwd=str(tmp_path), model="test-model-other")
    auth_spec = _make_spec(
        executable,
        gdir,
        cwd=str(tmp_path),
        model="test-model-auth",
        on_error_hook=lambda _resp, _method: {"login_required": True},
    )

    session = AcpResidentSession(
        label="manager",
        runtime_label="Stub",
        parse_resident=lambda _cmd: auth_spec,
        warm_pool=pool,
    )

    async def run() -> tuple[int, dict[str, Any]]:
        t = pool.prime_in_background(
            other_spec,
            lambda: asyncio.sleep(
                0,
                result=WarmAcpHandle(
                    process=_StubProcess(501),  # type: ignore[arg-type]
                    session_id="s-other",
                    fingerprint="",
                    created_at=time.monotonic(),
                ),
            ),
            cwd=str(tmp_path),
        )
        assert t is not None
        await t
        assert pool.size == 1

        real_end = proc_tree.end

        async def hybrid_end(process: Any, *, label: str, known: Any = None) -> None:
            if isinstance(process, _StubProcess):
                await fake_end(process, label=label, known=known)
            else:
                await real_end(process, label=label, known=known)

        monkeypatch.setattr(proc_tree, "end", hybrid_end)

        await session.start([executable, "acp"], cwd=str(tmp_path), signature="sig-auth")
        turn = await session.run_turn("hi", lambda _e: asyncio.sleep(0))
        remaining = pool.size
        await session.stop()
        return remaining, turn.result_event

    remaining, result = _go(run())
    assert result["is_error"] is True and result["login_required"] is True
    assert remaining == 0
    assert 501 in ended


# --- Option-A blank-initialized generic warm pool & Agy WarmProcessKey ---


def test_warm_process_key_excludes_session_specific_fields_and_agy_helper_strips_flags(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from looper.agents.runtimes.agy import acp_mcp_servers, warm_process_key
    from looper.agents.runtimes.warm_pool import DEFAULT_MAX_TOTAL, WarmProcessKey

    assert DEFAULT_MAX_TOTAL == 4
    assert WarmAcpPool().max_total == 4

    # Same --gemini-dir (even with redundant slashes) + different cwd/prompt/mcp/model/resume -> SAME WarmProcessKey!
    shared_gdir = tmp_path / "g-shared"
    cmd_a = [
        "/usr/local/bin/agy",
        "acp",
        "--gemini-dir",
        str(shared_gdir),
        "--log-file",
        str(tmp_path / "a/cli.log"),
        "--prompt-file",
        str(tmp_path / "p1.md"),
        "--model",
        "model-a",
        "--mcp-config",
        str(tmp_path / "m1.json"),
        "--add-dir",
        str(tmp_path / "d1"),
        "--disable-telemetry",
    ]
    cmd_b = [
        "/usr/local/bin/agy",
        "acp",
        f"--gemini-dir={shared_gdir}/.",
        "--log-file",
        str(tmp_path / "b/cli.log"),
        "--prompt-file",
        str(tmp_path / "p2.md"),
        "--model",
        "model-b",
        "--mcp-config",
        str(tmp_path / "m2.json"),
        "--resume",
        "sess-123",
        "--disable-telemetry",
    ]
    key_a = warm_process_key(cmd_a)
    key_b = warm_process_key(cmd_b)
    assert isinstance(key_a, WarmProcessKey)
    assert key_a == key_b
    assert hash(key_a) == hash(key_b)
    assert key_a.runtime_name == "agy"
    assert key_a.executable == "/usr/local/bin/agy"
    assert key_a.base_argv == ("acp", "--disable-telemetry")
    assert key_a.account_key == "default"
    assert key_a.permission_mode == "bypassPermissions"
    assert key_a.gemini_dir == os.path.normpath(str(shared_gdir))

    # Distinct --gemini-dir MUST produce distinct WarmProcessKey (never cross-adopt mismatched --gemini-dir).
    cmd_other_gdir = [
        "/usr/local/bin/agy",
        "acp",
        "--gemini-dir",
        str(tmp_path / "g-other"),
        "--disable-telemetry",
    ]
    key_other_gdir = warm_process_key(cmd_other_gdir)
    assert key_other_gdir != key_a
    assert key_other_gdir.gemini_dir == os.path.normpath(str(tmp_path / "g-other"))

    # Different permission mode or account produces distinct WarmProcessKey.
    key_ro = warm_process_key([*cmd_a, "--read-only"])
    key_pt = warm_process_key([*cmd_a, "--platform-tools-only"])
    key_acct = warm_process_key([*cmd_a, "--pool-relpath", "accounts/acct-2", "--pool-slot", "slot-b"])
    assert key_ro.permission_mode == "default" and key_ro != key_a
    assert key_pt != key_a and key_pt != key_ro
    assert "--include-default-customizations=false" in key_pt.base_argv
    assert key_acct.account_key == "pool:accounts/acct-2:slot-b" and key_acct != key_a

    # acp_mcp_servers supports type="http" with both dict and ACP-list headers.
    mcp_cfg = tmp_path / "mcp.json"
    mcp_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "looper-http": {
                        "type": "http",
                        "url": "http://127.0.0.1:8767/mcp",
                        "headers": {"Authorization": "Bearer secret-1"},
                    },
                    "looper-list": {
                        "type": "streamable-http",
                        "url": "http://127.0.0.1:8767/mcp2",
                        "headers": [{"name": "Authorization", "value": "Bearer secret-2"}],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    passed, skipped = acp_mcp_servers(SimpleNamespace(mcp_config=str(mcp_cfg)))
    assert skipped == []
    assert passed == [
        {
            "type": "http",
            "name": "looper-http",
            "url": "http://127.0.0.1:8767/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer secret-1"}],
        },
        {
            "type": "http",
            "name": "looper-list",
            "url": "http://127.0.0.1:8767/mcp2",
            "headers": [{"name": "Authorization", "value": "Bearer secret-2"}],
        },
    ]


def test_option_a_blank_pool_prime_adopt_isolation_replenish_and_metrics(tmp_path: Path) -> None:
    from looper.agents.runtimes.warm_pool import WarmProcessKey

    executable, trace = _executable(tmp_path, "multi_turn", name="fake-opt-a")
    key = WarmProcessKey(
        runtime_name="agy",
        executable=executable,
        base_argv=("acp", "--disable-telemetry"),
        account_key="default",
        permission_mode="bypassPermissions",
    )
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)

    async def run() -> dict[str, Any]:
        # Miss on empty pool increments misses.
        assert await pool.adopt_initialized(key) is None
        assert pool.misses == 1 and pool.hits == 0

        # Prime two dedicated blank-initialized processes under the same key.
        h1 = await pool.prime_initialized(key, command=[executable, "acp", "--disable-telemetry"], cwd=str(tmp_path))
        h2 = await pool.prime_initialized(key, command=[executable, "acp", "--disable-telemetry"], cwd=str(tmp_path))
        assert h1 is not None and h2 is not None
        assert h1.process.pid != h2.process.pid
        assert h1.reader is not None and h1.writer is not None
        assert isinstance(h1.capabilities, dict) and h1.capabilities.get("loadSession") is True
        assert pool.primed == 2 and pool.initialized_size == 2

        # Concurrent atomic adoption returns two DISTINCT processes (1 process per session, zero sharing).
        adopted_a, adopted_b = await asyncio.gather(
            pool.adopt_initialized(key, replenish=True),
            pool.adopt_initialized(key, replenish=True),
        )
        assert adopted_a is not None and adopted_b is not None
        assert adopted_a.process.pid != adopted_b.process.pid
        assert pool.hits == 2

        # Background replenishment was scheduled and finishes cleanly.
        replenish_task = pool._init_priming.get(key)
        if replenish_task is not None:
            await replenish_task
        replenished_size = pool.initialized_size
        metrics_before_close = pool.metrics()

        await proc_tree.end(adopted_a.process, label="test-a")
        await proc_tree.end(adopted_b.process, label="test-b")
        evicted_on_close = await pool.close_all()
        return {
            "replenished_size": replenished_size,
            "metrics_before_close": metrics_before_close,
            "evicted_on_close": evicted_on_close,
            "final_metrics": pool.metrics(),
        }

    out = _go(run())
    assert out["replenished_size"] >= 1
    assert out["metrics_before_close"]["hits"] == 2
    assert out["metrics_before_close"]["misses"] == 1
    assert out["metrics_before_close"]["primed"] >= 3
    assert out["evicted_on_close"] == out["replenished_size"]
    assert out["final_metrics"]["initialized_idle"] == 0
    assert out["final_metrics"]["in_flight"] == 0
    # Verify NO session/new was ever sent during prime_initialized!
    methods = [r["method"] for r in _requests(trace)]
    assert methods and all(m == "initialize" for m in methods)


def test_option_a_blank_pool_evicts_dead_expired_and_lru_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from looper.agents.runtimes.warm_pool import WarmInitializedHandle, WarmProcessKey

    clock = _FakeClock(2000.0)
    pool = WarmAcpPool(max_total=2, idle_ttl_seconds=60.0, clock=clock)
    ended: list[int] = []

    async def fake_end(process: Any, *, label: str, known: Any = None) -> None:
        del label, known
        ended.append(process.pid)
        process.returncode = -15

    monkeypatch.setattr(proc_tree, "end", fake_end)

    key = WarmProcessKey("agy", "/bin/agy", ("acp",), "default", "bypassPermissions")

    async def make_init(pid: int, *, returncode: int | None = None) -> WarmInitializedHandle:
        proc = _StubProcess(pid, returncode=returncode)
        return WarmInitializedHandle(
            key=key,
            process=proc,  # type: ignore[arg-type]
            reader=proc.stdout,  # type: ignore[arg-type]
            writer=proc.stdin,  # type: ignore[arg-type]
            capabilities={},
            created_at=clock(),
            label=f"init-{pid}",
        )

    async def run() -> None:
        await pool.prime_initialized(key, command=["/bin/agy"], spawner=lambda: make_init(10))
        clock.advance(1.0)
        await pool.prime_initialized(key, command=["/bin/agy"], spawner=lambda: make_init(20))
        clock.advance(1.0)
        # 3rd prime exceeds max_total=2 -> evicts oldest (pid 10).
        await pool.prime_initialized(key, command=["/bin/agy"], spawner=lambda: make_init(30))
        assert pool.initialized_size == 2
        assert ended == [10]
        assert pool.evicted == 1

        # Kill pid 20 and expire pid 30 -> adopt_initialized evicts both and returns None.
        pool._initialized[0].process.returncode = 1
        clock.advance(61.0)
        adopted = await pool.adopt_initialized(key, replenish=False)
        assert adopted is None
        assert pool.initialized_size == 0
        assert set(ended) == {10, 20, 30}
        assert pool.evicted == 3
        assert pool.misses == 1

    _go(run())


def test_prime_agy_blank_in_background_gemini_dir_isolation_and_shutdown(tmp_path: Path) -> None:
    from looper.agents.runtimes.agy import warm_process_key
    from looper.agents.runtimes.warm_pool import prime_agy_blank_in_background

    executable, _ = _executable(tmp_path, "multi_turn", name="fake-agy-bg")
    g1 = tmp_path / "gdir-1"
    g2 = tmp_path / "gdir-2"
    g1.mkdir()
    g2.mkdir()
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)

    async def run() -> tuple[int, list[int | None]]:
        t1 = prime_agy_blank_in_background(executable=executable, gemini_dir=g1, cwd=str(tmp_path), pool=pool)
        assert t1 is not None
        await t1
        assert pool.initialized_size == 1

        # Mismatched --gemini-dir MUST miss and leave g1's blank handle untouched.
        key_g2 = warm_process_key([executable, "acp", "--gemini-dir", str(g2), "--disable-telemetry"])
        assert await pool.adopt_initialized(key_g2) is None
        assert pool.initialized_size == 1

        # Prime a second blank process for g2, then verify shutdown() terminates all children cleanly.
        t2 = prime_agy_blank_in_background(executable=executable, gemini_dir=g2, cwd=str(tmp_path), pool=pool)
        assert t2 is not None
        await t2
        assert pool.initialized_size == 2
        procs = [h.process for h in pool._initialized]
        assert all(p.returncode is None for p in procs)

        terminated = await pool.shutdown()
        assert pool.initialized_size == 0
        assert pool.in_flight == 0
        return terminated, [p.returncode for p in procs]

    terminated, codes = _go(run())
    assert terminated == 2
    assert all(code is not None for code in codes)


