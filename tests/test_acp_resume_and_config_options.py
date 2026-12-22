"""Tests for ACP v1 ``session/resume``, ``session/set_config_option``, ``turn_usage_hook``, and generic warm prewarming."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from looper.agents import proc_tree
from looper.agents.runtimes import StopMethod
from looper.agents.runtimes.acp_resident import AcpResidentSession, AcpResidentSpec
from looper.agents.runtimes.warm_pool import (
    WarmAcpPool,
    WarmProcessKey,
    _parse_init_can_resume,
    _parse_init_capabilities,
    schedule_initialized_prewarm,
    spec_fingerprint,
)

_FAKE_DSH_ACP_SCRIPT = r'''
import json
import os
import sys
import time

args = sys.argv[1:]
trace_path = args[args.index("--trace") + 1]
can_load = "--can-load" in args
can_resume = "--no-resume" not in args
can_add_dirs = "--can-add-dirs" in args
strict_no_add_dirs = "--strict-no-add-dirs" in args
resume_fail_code = int(args[args.index("--resume-fail-code") + 1]) if "--resume-fail-code" in args else None
bad_config_value = args[args.index("--bad-config-value") + 1] if "--bad-config-value" in args else None
emit_usage = "--emit-usage" in args
slow_prompt = "--slow-prompt" in args

known_sessions: set[str] = set()
for idx, tok in enumerate(args):
    if tok == "--seed-session" and idx + 1 < len(args):
        known_sessions.add(args[idx + 1])

def record(msg):
    entry = {"pid": os.getpid(), **msg}
    with open(trace_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

def send(msg):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}, ensure_ascii=False) + "\n")
    sys.stdout.flush()

counter = 0
pending_cancel_prompt_id = None

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    record(msg)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        session_caps = {"close": {}, "list": {}}
        if can_resume:
            session_caps["resume"] = {}
        if can_add_dirs:
            session_caps["additionalDirectories"] = {}
        agent_caps = {"sessionCapabilities": session_caps}
        if can_load:
            agent_caps["loadSession"] = True
        send({
            "id": req_id,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": agent_caps,
            },
        })
        continue

    if method == "session/new":
        if strict_no_add_dirs and params.get("additionalDirectories"):
            send({"id": req_id, "error": {"code": -32602, "message": "additionalDirectories is not supported"}})
            continue
        counter += 1
        sid = f"dsh-sess-{os.getpid()}-{counter}"
        known_sessions.add(sid)
        send({"id": req_id, "result": {"sessionId": sid, "configOptions": []}})
        continue

    if method == "session/resume":
        if strict_no_add_dirs and params.get("additionalDirectories"):
            send({"id": req_id, "error": {"code": -32602, "message": "additionalDirectories is not supported"}})
            continue
        sid = params.get("sessionId")
        if resume_fail_code is not None:
            send({"id": req_id, "error": {"code": resume_fail_code, "message": f"resume rejected ({resume_fail_code})"}})
            continue
        if sid not in known_sessions:
            send({"id": req_id, "error": {"code": -32002, "message": f"session {sid!r} not found"}})
            continue
        send({"id": req_id, "result": {"configOptions": []}})
        continue

    if method == "session/set_config_option":
        if bad_config_value is not None and params.get("value") == bad_config_value:
            send({"id": req_id, "error": {"code": -32602, "message": f"invalid config option value: {bad_config_value}"}})
            continue
        send({"id": req_id, "result": {"configOptions": []}})
        continue

    if method == "session/cancel":
        if pending_cancel_prompt_id is not None:
            send({"id": pending_cancel_prompt_id, "result": {"stopReason": "cancelled"}})
            pending_cancel_prompt_id = None
        continue

    if method == "session/prompt":
        sid = params.get("sessionId")
        parts = params.get("prompt") or []
        last_text = parts[-1].get("text", "") if parts else ""
        if slow_prompt:
            send({
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"partial:{last_text}"},
                    },
                },
            })
            pending_cancel_prompt_id = req_id
            continue
        send({
            "method": "session/update",
            "params": {
                "sessionId": sid,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"ok|parts={len(parts)}|{last_text}"},
                },
            },
        })
        result = {"stopReason": "end_turn"}
        if emit_usage:
            result["usage"] = {
                "inputTokens": 50,
                "outputTokens": 10,
                "thoughtTokens": 5,
                "cachedReadTokens": 20,
                "cachedWriteTokens": 4,
            }
        send({"id": req_id, "result": result})
        continue

    if req_id is not None:
        send({"id": req_id, "error": {"code": -32601, "message": f"unknown method: {method}"}})
'''


def _fake_executable(
    tmp_path: Path,
    *,
    name: str = "fake-dsh-acp",
    extra_args: tuple[str, ...] = (),
) -> tuple[str, Path]:
    script_py = tmp_path / f"{name}.py"
    script_py.write_text(_FAKE_DSH_ACP_SCRIPT, encoding="utf-8")
    trace = tmp_path / f"{name}.trace.jsonl"
    wrapper = tmp_path / name
    joined_extra = " ".join(f'"{a}"' for a in extra_args)
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -u "{script_py}" --trace "{trace}" {joined_extra} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return str(wrapper), trace


def _traced(trace: Path) -> list[dict[str, Any]]:
    if not trace.exists():
        return []
    return [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line.strip()]


class _Events:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        self.seen.append(event)


def _go(coro: Any) -> Any:
    async def _bounded() -> Any:
        async with asyncio.timeout(30):
            return await coro

    return asyncio.run(_bounded())


# --- 1. Capability parsing & WarmInitializedHandle.can_resume ---


def test_parse_init_can_resume_and_warm_initialized_handle_captures_flag(tmp_path: Path) -> None:
    dsh_init = {
        "protocolVersion": 1,
        "agentCapabilities": {"sessionCapabilities": {"close": {}, "list": {}, "resume": {}}},
    }
    caps, can_load, can_add_dirs, can_append = _parse_init_capabilities(dsh_init)
    assert caps == {"sessionCapabilities": {"close": {}, "list": {}, "resume": {}}}
    assert can_load is False
    assert can_add_dirs is False
    assert can_append is False
    assert _parse_init_can_resume(dsh_init) is True
    assert _parse_init_can_resume({"agentCapabilities": {"sessionCapabilities": {"resume": False}}}) is False
    assert _parse_init_can_resume({"agentCapabilities": {"sessionCapabilities": {"resume": None}}}) is False
    assert _parse_init_can_resume({"agentCapabilities": {"loadSession": True}}) is False
    assert _parse_init_can_resume({}) is False

    executable, trace = _fake_executable(tmp_path, name="fake-dsh-caps")
    key = WarmProcessKey(
        runtime_name="dsh",
        executable=executable,
        base_argv=("--profile", "acp"),
        account_key="deepseek-official",
        permission_mode="bypassPermissions",
        state_dir=str(tmp_path / "dsh-home"),
    )
    assert key.state_dir == str(tmp_path / "dsh-home")
    assert key.gemini_dir == key.state_dir

    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)

    async def run() -> tuple[bool, bool, bool]:
        handle = await pool.prime_initialized(
            key,
            command=[executable, "--profile", "acp"],
            cwd=str(tmp_path),
        )
        assert handle is not None
        flags = (handle.can_load, handle.can_resume, handle.can_add_directories)
        await pool.close_all()
        return flags

    can_load_h, can_resume_h, can_add_h = _go(run())
    assert can_load_h is False
    assert can_resume_h is True
    assert can_add_h is False
    assert [r["method"] for r in _traced(trace)] == ["initialize"]


# --- 2. Adopt warm blank process (0 extra initialize) + session/new + session/set_config_option ---


def test_adopt_warm_blank_sends_zero_extra_initialize_and_sets_config_options(tmp_path: Path) -> None:
    executable, trace = _fake_executable(tmp_path, name="fake-dsh-warm", extra_args=("--strict-no-add-dirs",))
    state_dir = tmp_path / "dsh-home"
    state_dir.mkdir()
    key = WarmProcessKey(
        runtime_name="dsh",
        executable=executable,
        base_argv=("--profile", "acp"),
        account_key="deepseek-official",
        permission_mode="bypassPermissions",
        state_dir=str(state_dir),
    )
    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)
    config_options = (
        ("model", '["deepseek-official","deepseek-v4-pro"]'),
        ("reasoning_effort", "high"),
    )

    def parse(_cmd: list[str]) -> AcpResidentSpec:
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            set_model=False,
            config_options=config_options,
            directories=(str(tmp_path / "extra-dir"),),  # must be omitted when can_add_directories=False
            warm_key=key,
        )

    session = AcpResidentSession(label="dsh-worker", runtime_label="DSH", parse_resident=parse, warm_pool=pool)

    async def run() -> tuple[int, int | None, Any]:
        handle = await pool.prime_initialized(key, command=[executable, "--profile", "acp"], cwd=str(tmp_path))
        assert handle is not None and handle.can_resume is True
        warm_pid = handle.process.pid
        assert [r["method"] for r in _traced(trace)] == ["initialize"]

        events = _Events()
        await session.start([executable, "--profile", "acp"], cwd=str(tmp_path), signature="sig-1")
        turn = await session.run_turn("hello dsh", events)
        adopted_pid = session.pid
        await session.stop()
        await pool.close_all()
        return warm_pid, adopted_pid, turn

    warm_pid, adopted_pid, turn = _go(run())
    assert adopted_pid == warm_pid
    assert turn.result_event["is_error"] is False
    assert turn.result_event["result"] == "ok|parts=1|hello dsh"

    adopted_reqs = [r for r in _traced(trace) if r["pid"] == warm_pid]
    methods = [r["method"] for r in adopted_reqs]
    assert methods == [
        "initialize",
        "session/new",
        "session/set_config_option",
        "session/set_config_option",
        "session/prompt",
    ]
    new_req = adopted_reqs[1]
    assert "additionalDirectories" not in new_req["params"]
    sid = turn.result_event["session_id"]
    assert adopted_reqs[2]["params"] == {
        "sessionId": sid,
        "configId": "model",
        "value": '["deepseek-official","deepseek-v4-pro"]',
    }
    assert adopted_reqs[3]["params"] == {
        "sessionId": sid,
        "configId": "reasoning_effort",
        "value": "high",
    }


# --- 3. session/resume success & error fallback to session/new ---


def test_session_resume_success_skips_prompt_file_and_applies_config_options(tmp_path: Path) -> None:
    executable, trace = _fake_executable(
        tmp_path,
        name="fake-dsh-resume-ok",
        extra_args=("--seed-session", "saved-dsh-1", "--strict-no-add-dirs"),
    )
    contract = tmp_path / "contract.md"
    contract.write_text("STATIC SYSTEM CONTRACT\n", encoding="utf-8")
    mcp = ({"type": "http", "name": "looper", "url": "http://127.0.0.1:9999/mcp", "headers": []},)

    def parse(cmd: list[str]) -> AcpResidentSpec:
        sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            session_id=sid,
            model="deepseek-v4-pro",
            set_model=False,
            config_options=(("reasoning_effort", "high"),),
            prompt_file=contract,
            mcp_servers=mcp,
            directories=(str(tmp_path / "ignored-dir"),),
        )

    session = AcpResidentSession(label="dsh-mgr", runtime_label="DSH", parse_resident=parse, use_warm_pool=False)

    async def run() -> tuple[Any, str | None]:
        events = _Events()
        await session.start([executable, "--profile", "acp", "--resume", "saved-dsh-1"], cwd=str(tmp_path), signature="s1")
        turn = await session.run_turn("follow up", events)
        sid = session.session_id
        await session.stop()
        return turn, sid

    turn, sid = _go(run())
    assert sid == "saved-dsh-1"
    assert turn.result_event["is_error"] is False
    # Resumed session MUST NOT re-inject prompt_file (parts=1).
    assert turn.result_event["result"] == "ok|parts=1|follow up"

    reqs = _traced(trace)
    assert [r["method"] for r in reqs] == [
        "initialize",
        "session/resume",
        "session/set_config_option",
        "session/prompt",
    ]
    resume_params = reqs[1]["params"]
    assert resume_params == {
        "sessionId": "saved-dsh-1",
        "cwd": str(tmp_path),
        "mcpServers": list(mcp),
    }
    assert "additionalDirectories" not in resume_params
    assert reqs[2]["params"] == {"sessionId": "saved-dsh-1", "configId": "reasoning_effort", "value": "high"}


@pytest.mark.parametrize("fail_code", [-32002, -32602])
def test_session_resume_error_falls_back_to_session_new_and_injects_turn1_prompt_file(
    tmp_path: Path, fail_code: int
) -> None:
    executable, trace = _fake_executable(
        tmp_path,
        name=f"fake-dsh-resume-fb-{abs(fail_code)}",
        extra_args=("--resume-fail-code", str(fail_code), "--strict-no-add-dirs"),
    )
    contract = tmp_path / "contract.md"
    contract.write_text("SYSTEM CONTRACT FOR FRESH SESSION\n", encoding="utf-8")
    new_sessions_seen: list[str] = []

    def parse(cmd: list[str]) -> AcpResidentSpec:
        sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            session_id=sid,
            model="deepseek-v4-pro",
            set_model=False,
            config_options=(("model", '["deepseek-official","deepseek-v4-pro"]'),),
            prompt_file=contract,
            on_new_session=new_sessions_seen.append,
        )

    session = AcpResidentSession(label="dsh-mgr", runtime_label="DSH", parse_resident=parse, use_warm_pool=False)

    async def run() -> tuple[Any, str | None]:
        events = _Events()
        await session.start([executable, "--profile", "acp", "--resume", "stale-sid"], cwd=str(tmp_path), signature="s1")
        turn = await session.run_turn("hello after fallback", events)
        sid = session.session_id
        await session.stop()
        return turn, sid

    turn, sid = _go(run())
    assert sid is not None and sid != "stale-sid" and sid.startswith("dsh-sess-")
    assert new_sessions_seen == [sid]
    assert turn.result_event["is_error"] is False
    # Fresh session created after fallback MUST inject Turn 1 prompt_file (parts=2).
    assert turn.result_event["result"] == "ok|parts=2|hello after fallback"

    reqs = _traced(trace)
    assert [r["method"] for r in reqs] == [
        "initialize",
        "session/resume",
        "session/new",
        "session/set_config_option",
        "session/prompt",
    ]
    assert reqs[3]["params"]["sessionId"] == sid
    assert reqs[4]["params"]["prompt"] == [
        {"type": "text", "text": "SYSTEM CONTRACT FOR FRESH SESSION\n"},
        {"type": "text", "text": "hello after fallback"},
    ]


def test_session_resume_auth_error_does_not_fall_back_to_session_new(tmp_path: Path) -> None:
    executable, trace = _fake_executable(
        tmp_path,
        name="fake-dsh-resume-auth",
        extra_args=("--resume-fail-code", "-32001"),
    )

    def parse(cmd: list[str]) -> AcpResidentSpec:
        sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            session_id=sid,
            on_error_hook=lambda _resp, _method: {"login_required": True},
        )

    session = AcpResidentSession(label="dsh-auth", runtime_label="DSH", parse_resident=parse, use_warm_pool=False)

    async def run() -> Any:
        events = _Events()
        await session.start([executable, "--profile", "acp", "--resume", "saved-1"], cwd=str(tmp_path), signature="s1")
        turn = await session.run_turn("hi", events)
        await session.stop()
        return turn

    turn = _go(run())
    assert turn.session_started is False
    assert turn.result_event["is_error"] is True
    assert turn.result_event["login_required"] is True
    assert [r["method"] for r in _traced(trace)] == ["initialize", "session/resume"]


# --- 4. session/set_config_option JSON-RPC error propagation ---


def test_set_config_option_error_propagates_and_leaves_session_uncommitted(tmp_path: Path) -> None:
    executable, trace = _fake_executable(
        tmp_path,
        name="fake-dsh-bad-cfg",
        extra_args=("--bad-config-value", "invalid-effort"),
    )
    hook_calls: list[str] = []

    def on_error(_resp: Mapping[str, Any], method: str) -> dict[str, Any]:
        hook_calls.append(method)
        return {"config_option_error": True}

    def parse(_cmd: list[str]) -> AcpResidentSpec:
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            set_model=False,
            config_options=(
                ("model", '["deepseek-official","deepseek-v4-pro"]'),
                ("reasoning_effort", "invalid-effort"),
            ),
            on_error_hook=on_error,
        )

    session = AcpResidentSession(label="dsh-cfg", runtime_label="DSH", parse_resident=parse, use_warm_pool=False)

    async def run() -> tuple[Any, str | None, bool, _Events]:
        events = _Events()
        await session.start([executable, "--profile", "acp"], cwd=str(tmp_path), signature="sig-bad")
        turn = await session.run_turn("hello", events)
        sid = session.session_id
        stale = session.stale("sig-bad")
        await session.stop()
        return turn, sid, stale, events

    turn, sid, stale, events = _go(run())
    assert turn.session_started is False
    assert turn.prompt_sent is False
    assert turn.result_event["is_error"] is True
    assert turn.result_event["config_option_error"] is True
    assert "session/set_config_option failed" in turn.result_event["errors"][0]
    assert "invalid-effort" in turn.result_event["errors"][0]
    assert sid is None and stale is True
    assert hook_calls == ["session/set_config_option"]
    assert events.seen[-1]["is_error"] is True
    assert "session/prompt" not in [r["method"] for r in _traced(trace)]


# --- 5. turn_usage_hook folding, cancellation, non-double-counting, and error resilience ---


def test_turn_usage_hook_folds_bucketed_tokens_into_result_and_totals(tmp_path: Path) -> None:
    executable, _ = _fake_executable(tmp_path, name="fake-dsh-usage")
    deltas = [
        {
            "input_tokens": 120,
            "output_tokens": 30,
            "reasoning_tokens": 15,
            "cache_read_input_tokens": 40,
            "cache_creation_input_tokens": 8,
        },
        {
            "input_tokens": 200,
            "output_tokens": 50,
            "reasoning_tokens": 10,
            "cache_read_input_tokens": 60,
            "cache_creation_input_tokens": 2,
        },
    ]
    seen_sids: list[str | None] = []

    async def usage_hook(session_id: str | None) -> Mapping[str, Any]:
        seen_sids.append(session_id)
        return deltas.pop(0)

    def parse(_cmd: list[str]) -> AcpResidentSpec:
        return AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            set_model=False,
            turn_usage_hook=usage_hook,
        )

    session = AcpResidentSession(label="dsh-usage", runtime_label="DSH", parse_resident=parse, use_warm_pool=False)

    async def run() -> tuple[Any, Any, Any, str | None]:
        events = _Events()
        await session.start([executable, "--profile", "acp"], cwd=str(tmp_path), signature="sig")
        t1 = await session.run_turn("first", events)
        t2 = await session.run_turn("second", events)
        sid = session.session_id
        totals = session.totals
        await session.stop()
        return t1, t2, totals, sid

    t1, t2, totals, sid = _go(run())
    assert seen_sids == [sid, sid]
    assert t1.result_event["usage_complete"] is True
    assert t1.result_event["usage"] == {
        "input_tokens": 120,
        "output_tokens": 45,  # 30 output + 15 reasoning
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 8,
    }
    assert t1.result_event["modelUsage"] == {
        "deepseek-v4-pro": {
            "inputTokens": 120,
            "outputTokens": 45,
            "cacheReadInputTokens": 40,
            "cacheCreationInputTokens": 8,
        }
    }
    assert t1.usage.input_tokens == 120
    assert t1.usage.output_tokens == 45
    assert t1.usage.cache_read_tokens == 40
    assert t1.usage.cache_creation_tokens == 8

    assert t2.usage.input_tokens == 200
    assert t2.usage.output_tokens == 60
    assert totals.input_tokens == 320
    assert totals.output_tokens == 105
    assert totals.cache_read_tokens == 100
    assert totals.cache_creation_tokens == 10


def test_turn_usage_hook_runs_on_cancelled_turn_and_skips_when_response_has_usage(tmp_path: Path) -> None:
    slow_exe, _ = _fake_executable(tmp_path, name="fake-dsh-cancel-usage", extra_args=("--slow-prompt",))
    cancel_hook_calls: list[str | None] = []

    async def cancel_hook(sid: str | None) -> Mapping[str, Any]:
        cancel_hook_calls.append(sid)
        return {"input_tokens": 77, "output_tokens": 11, "reasoning_tokens": 3}

    session = AcpResidentSession(
        label="dsh-cancel",
        runtime_label="DSH",
        parse_resident=lambda _cmd: AcpResidentSpec(
            argv=[slow_exe, "--profile", "acp"],
            runtime_name="dsh",
            executable=slow_exe,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            turn_usage_hook=cancel_hook,
        ),
        use_warm_pool=False,
    )

    async def run_cancel() -> tuple[Any, Any, Any]:
        events = _Events()
        await session.start([slow_exe, "--profile", "acp"], cwd=str(tmp_path), signature="sig")
        saw_init = asyncio.Event()

        async def on_event(ev: dict[str, Any]) -> None:
            await events(ev)
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                saw_init.set()

        task = asyncio.create_task(session.run_turn("slow", on_event))
        async with asyncio.timeout(5):
            await saw_init.wait()
        await asyncio.sleep(0.05)
        stopped = await session.interrupt()
        turn = await task
        totals = session.totals
        await session.stop()
        return stopped, turn, totals

    stopped, turn, totals = _go(run_cancel())
    assert stopped is StopMethod.CANCEL
    assert turn.stopped is StopMethod.CANCEL
    assert turn.result_event["stop_reason"] == "cancelled"
    assert turn.result_event["usage_complete"] is True
    assert turn.result_event["usage"]["input_tokens"] == 77
    assert turn.result_event["usage"]["output_tokens"] == 14
    assert totals.input_tokens == 77 and totals.output_tokens == 14
    assert len(cancel_hook_calls) == 1 and cancel_hook_calls[0] is not None

    # When prompt response already includes billable usage, hook must NOT double-count.
    with_usage_exe, _ = _fake_executable(tmp_path, name="fake-dsh-has-usage", extra_args=("--emit-usage",))
    skipped_calls: list[str | None] = []

    async def should_not_double_count(sid: str | None) -> Mapping[str, Any]:
        skipped_calls.append(sid)
        return {"input_tokens": 999, "output_tokens": 999}

    s2 = AcpResidentSession(
        label="dsh-native-usage",
        runtime_label="DSH",
        parse_resident=lambda _cmd: AcpResidentSpec(
            argv=[with_usage_exe, "--profile", "acp"],
            runtime_name="dsh",
            executable=with_usage_exe,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            turn_usage_hook=should_not_double_count,
        ),
        use_warm_pool=False,
    )

    async def run_native() -> Any:
        await s2.start([with_usage_exe, "--profile", "acp"], cwd=str(tmp_path), signature="sig")
        t = await s2.run_turn("hello", _Events())
        await s2.stop()
        return t

    t_native = _go(run_native())
    assert skipped_calls == []
    assert t_native.usage.input_tokens == 50
    assert t_native.usage.output_tokens == 15


def test_turn_usage_hook_exception_logs_warning_and_keeps_turn_successful(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    executable, _ = _fake_executable(tmp_path, name="fake-dsh-hook-err")

    async def broken_hook(_sid: str | None) -> Mapping[str, Any]:
        raise RuntimeError("sqlite database is locked")

    session = AcpResidentSession(
        label="dsh-err-hook",
        runtime_label="DSH",
        parse_resident=lambda _cmd: AcpResidentSpec(
            argv=[executable, "--profile", "acp"],
            runtime_name="dsh",
            executable=executable,
            cwd=str(tmp_path),
            model="deepseek-v4-pro",
            turn_usage_hook=broken_hook,
        ),
        use_warm_pool=False,
    )

    async def run() -> Any:
        await session.start([executable, "--profile", "acp"], cwd=str(tmp_path), signature="sig")
        turn = await session.run_turn("still works", _Events())
        await session.stop()
        return turn

    with caplog.at_level(logging.WARNING, logger="looper.agents.runtimes.acp_resident"):
        turn = _go(run())

    assert turn.result_event["is_error"] is False
    assert turn.result_event["result"] == "ok|parts=1|still works"
    assert turn.result_event["usage_complete"] is False
    assert any("turn_usage_hook failed" in rec.message and "sqlite database is locked" in rec.message for rec in caplog.records)


# --- 6. additionalDirectories gating ---


def test_additional_directories_included_only_when_capability_advertised(tmp_path: Path) -> None:
    extra_dir = str(tmp_path / "extra")
    # Without capability: omitted cleanly.
    exe_no, trace_no = _fake_executable(tmp_path, name="fake-no-add-dirs", extra_args=("--strict-no-add-dirs",))
    s_no = AcpResidentSession(
        label="no-add",
        runtime_label="DSH",
        parse_resident=lambda _cmd: AcpResidentSpec(
            argv=[exe_no, "--profile", "acp"],
            runtime_name="dsh",
            executable=exe_no,
            cwd=str(tmp_path),
            directories=(extra_dir,),
        ),
        use_warm_pool=False,
    )
    # With capability: included on both session/new and session/resume.
    exe_yes, trace_yes = _fake_executable(
        tmp_path,
        name="fake-yes-add-dirs",
        extra_args=("--can-add-dirs", "--seed-session", "seeded-1"),
    )
    s_yes = AcpResidentSession(
        label="yes-add",
        runtime_label="DSH",
        parse_resident=lambda cmd: AcpResidentSpec(
            argv=[exe_yes, "--profile", "acp"],
            runtime_name="dsh",
            executable=exe_yes,
            cwd=str(tmp_path),
            session_id=cmd[cmd.index("--resume") + 1] if "--resume" in cmd else None,
            directories=(extra_dir,),
        ),
        use_warm_pool=False,
    )

    async def run() -> tuple[Any, Any, Any]:
        await s_no.start([exe_no, "--profile", "acp"], cwd=str(tmp_path), signature="a")
        t_no = await s_no.run_turn("one", _Events())
        await s_no.stop()

        await s_yes.start([exe_yes, "--profile", "acp"], cwd=str(tmp_path), signature="b")
        t_yes_new = await s_yes.run_turn("two", _Events())
        await s_yes.stop()

        await s_yes.start([exe_yes, "--profile", "acp", "--resume", "seeded-1"], cwd=str(tmp_path), signature="c")
        t_yes_res = await s_yes.run_turn("three", _Events())
        await s_yes.stop()
        return t_no, t_yes_new, t_yes_res

    t_no, t_yes_new, t_yes_res = _go(run())
    assert t_no.result_event["is_error"] is False
    assert t_yes_new.result_event["is_error"] is False
    assert t_yes_res.result_event["is_error"] is False

    new_no = next(r for r in _traced(trace_no) if r["method"] == "session/new")
    assert "additionalDirectories" not in new_no["params"]

    yes_reqs = _traced(trace_yes)
    new_yes = next(r for r in yes_reqs if r["method"] == "session/new")
    res_yes = next(r for r in yes_reqs if r["method"] == "session/resume")
    assert new_yes["params"]["additionalDirectories"] == [extra_dir]
    assert res_yes["params"]["additionalDirectories"] == [extra_dir]


# --- 7. Generic schedule_initialized_prewarm for non-agy runtime ("dsh") ---


def test_generic_schedule_initialized_prewarm_for_dsh_atomic_adopt_replenish_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable, trace = _fake_executable(tmp_path, name="fake-dsh-prewarm")
    home_a = str(tmp_path / "dsh-home-a")
    home_b = str(tmp_path / "dsh-home-b")

    key_a = WarmProcessKey(
        runtime_name="dsh",
        executable=executable,
        base_argv=("--profile", "acp"),
        account_key="deepseek-official",
        permission_mode="bypassPermissions",
        state_dir=home_a,
    )
    key_a_compat = WarmProcessKey(
        runtime_name="dsh",
        executable=executable,
        base_argv=("--profile", "acp"),
        account_key="deepseek-official",
        permission_mode="bypassPermissions",
        gemini_dir=home_a,
    )
    assert key_a == key_a_compat and hash(key_a) == hash(key_a_compat)
    assert key_a.state_dir == home_a and key_a.gemini_dir == home_a
    with pytest.raises(ValueError, match="conflicting"):
        WarmProcessKey("dsh", executable, ("--profile", "acp"), "acct", "bypassPermissions", home_a, state_dir=home_b)

    # Also verify spec_fingerprint distinguishes config_options.
    spec_opt_a = AcpResidentSpec(argv=[executable], runtime_name="dsh", config_options=(("reasoning_effort", "low"),))
    spec_opt_b = AcpResidentSpec(argv=[executable], runtime_name="dsh", config_options=(("reasoning_effort", "high"),))
    assert spec_fingerprint(spec_opt_a) != spec_fingerprint(spec_opt_b)

    pool = WarmAcpPool(max_total=4, idle_ttl_seconds=600.0)
    ended_pids: list[int] = []
    orig_end = proc_tree.end

    async def tracking_end(process: Any, *, label: str, known: Any = None) -> None:
        ended_pids.append(process.pid)
        await orig_end(process, label=label, known=known)

    monkeypatch.setattr(proc_tree, "end", tracking_end)

    async def run() -> dict[str, Any]:
        # Disabled default pool returns None when no explicit pool is passed under pytest.
        monkeypatch.delenv("LOOPER_ACP_WARM_POOL", raising=False)
        assert schedule_initialized_prewarm(key_a, command=[executable, "--profile", "acp"], cwd=str(tmp_path)) is None

        # Schedule generic non-agy prewarm into explicit pool.
        t1 = schedule_initialized_prewarm(
            key_a,
            command=[executable, "--profile", "acp"],
            cwd=str(tmp_path),
            pool=pool,
            target_count=1,
        )
        assert t1 is not None
        await t1
        assert pool.initialized_size == 1
        assert pool._initialized[0].label == "dsh (warm-init)"
        assert pool._initialized[0].can_resume is True

        # Prime a second blank process so concurrent adoption gets two distinct PIDs.
        h2 = await pool.prime_initialized(key_a, command=[executable, "--profile", "acp"], cwd=str(tmp_path))
        assert h2 is not None and pool.initialized_size == 2

        # Mismatched state_dir must miss.
        key_b = WarmProcessKey("dsh", executable, ("--profile", "acp"), "deepseek-official", "bypassPermissions", state_dir=home_b)
        assert await pool.adopt_initialized(key_b) is None

        # Concurrent atomic adoption -> two distinct PIDs + automatic replenishment.
        adopted_1, adopted_2 = await asyncio.gather(
            pool.adopt_initialized(key_a, replenish=True),
            pool.adopt_initialized(key_a, replenish=True),
        )
        assert adopted_1 is not None and adopted_2 is not None
        assert adopted_1.process.pid != adopted_2.process.pid
        assert adopted_1.can_resume is True and adopted_2.can_resume is True

        replenish_task = pool._init_priming.get(key_a)
        if replenish_task is not None:
            await replenish_task
        replenished_pids = [h.process.pid for h in pool._initialized]
        assert len(replenished_pids) >= 1

        await proc_tree.end(adopted_1.process, label="test-adopted-1")
        await proc_tree.end(adopted_2.process, label="test-adopted-2")
        shutdown_evicted = await pool.shutdown()
        return {
            "adopted_pids": (adopted_1.process.pid, adopted_2.process.pid),
            "replenished_pids": replenished_pids,
            "shutdown_evicted": shutdown_evicted,
            "final_size": pool.initialized_size,
            "in_flight": pool.in_flight,
        }

    out = _go(run())
    assert out["shutdown_evicted"] == len(out["replenished_pids"])
    assert out["final_size"] == 0 and out["in_flight"] == 0
    for pid in out["replenished_pids"]:
        assert pid in ended_pids
    # Only initialize was ever called during blank prewarming & replenishment.
    methods = [r["method"] for r in _traced(trace)]
    assert methods and all(m == "initialize" for m in methods)


# --- 8. Concurrency & resource-cleanup regressions ---


def test_concurrent_stop_during_proc_tree_track_does_not_leak_ticker_or_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from looper.agents.runtimes.warm_pool import WarmAcpHandle, WarmInitializedHandle

    executable, _ = _fake_executable(tmp_path, name="fake-dsh-stop-race")
    entered = threading.Event()
    release = threading.Event()
    orig_track = proc_tree.track
    tracked_trees: list[proc_tree.TurnTree] = []

    def blocking_track(process: Any, *, label: str = "agent") -> proc_tree.TurnTree:
        entered.set()
        release.wait(timeout=5.0)
        tree = orig_track(process, label=label)
        tracked_trees.append(tree)
        return tree

    monkeypatch.setattr(proc_tree, "track", blocking_track)

    async def run() -> None:
        # Case A: _spawn races with concurrent _end_process() while proc_tree.track is running.
        session = AcpResidentSession(
            label="race-spawn",
            runtime_label="DSH",
            parse_resident=lambda _cmd: AcpResidentSpec(
                argv=[executable, "--profile", "acp"],
                runtime_name="dsh",
                executable=executable,
                cwd=str(tmp_path),
            ),
            use_warm_pool=False,
        )
        await session.start([executable, "--profile", "acp"], cwd=str(tmp_path), signature="sig")
        spawn_task = asyncio.create_task(session._spawn())
        while not entered.is_set():
            await asyncio.sleep(0.01)
        # Concurrent stop clears self._process and ends the subprocess before track() returns.
        await session._end_process()
        release.set()
        with pytest.raises(ConnectionError, match="ACP process ended"):
            await spawn_task
        assert session._tree is None
        assert session._tasks == []
        assert session._stderr is None
        assert tracked_trees and tracked_trees[-1]._ticker is None

        # Case B: _adopt_initialized_handle (with tree=None) races with concurrent _end_process().
        entered.clear()
        release.clear()
        proc = await proc_tree.spawn(
            executable, "--profile", "acp",
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr_task = asyncio.create_task(asyncio.sleep(60, result=""))
        key = WarmProcessKey("dsh", executable, ("--profile", "acp"), "acct", "bypassPermissions")
        init_handle = WarmInitializedHandle(
            key=key,
            process=proc,
            reader=proc.stdout,
            writer=proc.stdin,
            capabilities={},
            created_at=0.0,
            stderr_task=stderr_task,
            tree=None,
        )
        adopt_task = asyncio.create_task(session._adopt_initialized_handle(init_handle))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        await session._end_process()
        release.set()
        with pytest.raises(ConnectionError, match="ACP process ended"):
            await adopt_task
        assert stderr_task.cancelled()
        assert session._tree is None
        assert session._tasks == []
        assert tracked_trees[-1]._ticker is None

        # Case C: _adopt_warm_handle (with tree=None) races with concurrent _end_process().
        entered.clear()
        release.clear()
        proc2 = await proc_tree.spawn(
            executable, "--profile", "acp",
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr_task2 = asyncio.create_task(asyncio.sleep(60, result=""))
        warm_handle = WarmAcpHandle(
            process=proc2,
            session_id="sid-race",
            fingerprint="fp",
            created_at=0.0,
            stderr_task=stderr_task2,
            tree=None,
        )
        adopt_warm_task = asyncio.create_task(session._adopt_warm_handle(warm_handle))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        await session._end_process()
        release.set()
        with pytest.raises(ConnectionError, match="ACP process ended"):
            await adopt_warm_task
        assert stderr_task2.cancelled()
        assert session._tree is None
        assert session._tasks == []
        assert tracked_trees[-1]._ticker is None

        # Case D: _end_process() with self._process is None still stops an attached tree ticker.
        orphan_tree = proc_tree.TurnTree(proc2, "orphan")
        orphan_tree.start_ticker()
        assert orphan_tree._ticker is not None
        session._process = None
        session._tree = orphan_tree
        await session._end_process()
        assert orphan_tree._ticker is None
        assert session._tree is None

    _go(run())


def test_warm_adoption_failure_cancels_handle_stderr_task_via_end_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from looper.agents.runtimes.warm_pool import WarmAcpHandle, WarmInitializedHandle

    executable, _ = _fake_executable(tmp_path, name="fake-dsh-stderr-cleanup")

    def boom_track(*_a: Any, **_kw: Any) -> proc_tree.TurnTree:
        raise RuntimeError("track exploded")

    monkeypatch.setattr(proc_tree, "track", boom_track)

    async def run() -> None:
        session = AcpResidentSession(
            label="adopt-fail",
            runtime_label="DSH",
            parse_resident=lambda _cmd: AcpResidentSpec(
                argv=[executable, "--profile", "acp"],
                runtime_name="dsh",
                executable=executable,
                cwd=str(tmp_path),
            ),
            use_warm_pool=False,
        )
        for kind in ("init", "warm"):
            proc = await proc_tree.spawn(
                executable, "--profile", "acp",
                cwd=str(tmp_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stderr_task = asyncio.create_task(asyncio.sleep(60, result=""))
            if kind == "init":
                handle = WarmInitializedHandle(
                    key=WarmProcessKey("dsh", executable, ("--profile", "acp"), "acct", "bypassPermissions"),
                    process=proc,
                    reader=proc.stdout,
                    writer=proc.stdin,
                    capabilities={},
                    created_at=0.0,
                    stderr_task=stderr_task,
                    tree=None,
                )
                with pytest.raises(RuntimeError, match="track exploded"):
                    await session._adopt_initialized_handle(handle)
            else:
                handle_w = WarmAcpHandle(
                    process=proc,
                    session_id="sid-err",
                    fingerprint="fp",
                    created_at=0.0,
                    stderr_task=stderr_task,
                    tree=None,
                )
                with pytest.raises(RuntimeError, match="track exploded"):
                    await session._adopt_warm_handle(handle_w)
            assert session._stderr is stderr_task
            await session._end_process()
            assert stderr_task.cancelled()
            assert session._stderr is None

    _go(run())


def test_terminate_handle_and_spawn_error_stop_ticker_and_pass_known_tree_groups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from looper.agents.runtimes.warm_pool import (
        WarmInitializedHandle,
        _terminate_handle,
        spawn_initialized_handle,
    )

    executable, _ = _fake_executable(tmp_path, name="fake-dsh-tree-cleanup")
    recorded_end_calls: list[tuple[int, dict[int, int] | None]] = []
    orig_end = proc_tree.end

    async def spy_end(process: Any, *, label: str, known: Any = None) -> None:
        recorded_end_calls.append((process.pid, dict(known) if known is not None else None))
        await orig_end(process, label=label, known=known)

    monkeypatch.setattr(proc_tree, "end", spy_end)

    async def run() -> None:
        # 1. _terminate_handle stops any active ticker and forwards tree._groups as known=.
        proc = await proc_tree.spawn(
            executable, "--profile", "acp",
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        tree = await asyncio.to_thread(proc_tree.track, proc, label="warm-test")
        tree._groups[999999] = proc.pid
        tree.start_ticker()
        assert tree._ticker is not None
        expected_known = dict(tree._groups)

        handle = WarmInitializedHandle(
            key=WarmProcessKey("dsh", executable, ("--profile", "acp"), "acct", "bypassPermissions"),
            process=proc,
            reader=proc.stdout,
            writer=proc.stdin,
            capabilities={},
            created_at=0.0,
            tree=tree,
        )
        await _terminate_handle(handle)
        assert tree._ticker is None
        assert recorded_end_calls[-1] == (proc.pid, expected_known)

        # 2. spawn_initialized_handle exception after proc_tree.track cleans up tree + passes known=.
        recorded_end_calls.clear()
        created_trees: list[proc_tree.TurnTree] = []
        orig_track = proc_tree.track

        def spy_track(p: Any, *, label: str = "agent") -> proc_tree.TurnTree:
            t = orig_track(p, label=label)
            t._groups[888888] = p.pid
            created_trees.append(t)
            return t

        monkeypatch.setattr(proc_tree, "track", spy_track)

        def broken_clock() -> float:
            raise RuntimeError("clock failed after track")

        key = WarmProcessKey("dsh", executable, ("--profile", "acp"), "acct", "bypassPermissions")
        with pytest.raises(RuntimeError, match="clock failed after track"):
            await spawn_initialized_handle(
                key,
                command=[executable, "--profile", "acp"],
                cwd=str(tmp_path),
                clock=broken_clock,
            )
        assert len(created_trees) == 1
        assert created_trees[0]._ticker is None
        assert len(recorded_end_calls) == 1
        assert recorded_end_calls[0][1] == dict(created_trees[0]._groups)

    _go(run())
