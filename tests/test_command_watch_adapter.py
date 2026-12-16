"""Tests for generic operator-configured ``CommandEntityWatchAdapter`` and ``EntityWatchPoller`` integration."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from looper.agents import entity_watch, entity_watch_poller, inbound_bus
from looper.db import digital_employee_autonomy as db_autonomy


def _make_watch(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "watch_id": "ew-cmd-1",
        "manager_id": "manager",
        "entity_kind": "change_request",
        "entity_ref": "org/service!101",
        "state": entity_watch.WatchState.WATCHING.value,
        "last_fingerprint": "rev-1",
        "attempt_count": 0,
        "max_attempts": 3,
        "human_takeover": False,
        "bot_allowlist": ["trusted-ci[bot]"],
        "metadata": {},
        "updated_at": "2026-12-16T00:00:00+00:00",
        "created_at": "2026-12-16T00:00:00+00:00",
    }
    base.update(overrides)
    return base


def _install_memory_store(monkeypatch: pytest.MonkeyPatch, initial_watches: list[dict[str, Any]]):
    store: dict[str, dict[str, Any]] = {row["watch_id"]: dict(row) for row in initial_watches}

    async def fake_list_watches(manager_id=None, *, state=None, entity_kind=None, pool=None):
        rows = list(store.values())
        if manager_id is not None:
            rows = [r for r in rows if r["manager_id"] == manager_id]
        if state is not None:
            rows = [r for r in rows if r["state"] == state]
        if entity_kind is not None:
            rows = [r for r in rows if r["entity_kind"] == entity_kind]
        return [dict(r) for r in rows]

    async def fake_get_watch(watch_id: str, *, pool=None):
        row = store.get(watch_id)
        return dict(row) if row is not None else None

    async def fake_upsert_watch(**kwargs: Any):
        wid = kwargs.get("watch_id") or f"ew-{len(store) + 1}"
        row = {
            "watch_id": wid,
            "manager_id": kwargs["manager_id"],
            "entity_kind": kwargs["entity_kind"],
            "entity_ref": kwargs["entity_ref"],
            "state": kwargs.get("state", "watching"),
            "last_fingerprint": kwargs.get("last_fingerprint", ""),
            "attempt_count": int(kwargs.get("attempt_count", 0)),
            "max_attempts": int(kwargs.get("max_attempts", 3)),
            "human_takeover": bool(kwargs.get("human_takeover", False)),
            "bot_allowlist": list(kwargs.get("bot_allowlist", ())),
            "metadata": dict(kwargs.get("metadata") or {}),
            "updated_at": "2026-12-16T00:05:00+00:00",
            "created_at": store.get(wid, {}).get("created_at", "2026-12-16T00:00:00+00:00"),
        }
        store[wid] = row
        return dict(row)

    monkeypatch.setattr(db_autonomy, "list_watches", fake_list_watches)
    monkeypatch.setattr(db_autonomy, "get_watch", fake_get_watch)
    monkeypatch.setattr(db_autonomy, "upsert_watch", fake_upsert_watch)
    return store


def _fake_dispatch_result(event: inbound_bus.InboundEvent) -> inbound_bus.InboundDispatchResult:
    return inbound_bus.InboundDispatchResult(
        decision=inbound_bus.EventDecision.DISPATCHED,
        deduped=False,
        event_record={"event_id": "evt-cmd-1", "dedupe_key": event.dedupe_key},
        routed_manager_id=event.routed_manager_id,
        watch=None,
        effective_capabilities=("chat", "tasks.read"),
        reason="dispatched",
    )


def _py_cmd(code: str, *extra_args: str) -> list[str]:
    return [sys.executable, "-c", code, *extra_args]


# --- 1. Protocol compliance, config validation, and factory wiring ---


def test_adapter_protocol_and_config_factory_validation() -> None:
    gh_adapter = entity_watch_poller.GitHubPREntityWatchAdapter()
    assert isinstance(gh_adapter, entity_watch_poller.EntityWatchAdapter)

    adapters = entity_watch_poller.build_command_watch_adapters(
        [
            {
                "name": "cr-watcher",
                "entity_kinds": ["change_request", "merge_request"],
                "argv": [sys.executable, "-c", "print('{}')", "{entity_ref}"],
                "timeout_seconds": 5.0,
                "source_kind": "webhook",
                "env_passthrough": ["CUSTOM_SAFE_FLAG"],
                "extra_env": {"MODE": "readonly"},
            }
        ]
    )
    assert len(adapters) == 1
    adapter = adapters[0]
    assert isinstance(adapter, entity_watch_poller.EntityWatchAdapter)
    assert adapter.name == "cr-watcher"
    assert adapter.entity_kinds == frozenset({"change_request", "merge_request"})
    assert adapter.supports(entity_watch.EntityWatch.from_mapping(_make_watch()))
    assert not adapter.supports(entity_watch.EntityWatch.from_mapping(_make_watch(entity_kind="github_pr")))

    # Env loader supports both JSON array and entity_kind-keyed JSON object, and returns () when unset.
    assert entity_watch_poller.load_command_watch_adapters_from_env({}) == ()
    env_array = {
        entity_watch_poller.COMMAND_WATCH_ADAPTERS_ENV_VAR: json.dumps(
            [{"entity_kind": "deploy_ticket", "argv": [sys.executable, "-c", "print('{}')"]}]
        )
    }
    loaded_arr = entity_watch_poller.load_command_watch_adapters_from_env(env_array)
    assert len(loaded_arr) == 1 and loaded_arr[0].entity_kinds == frozenset({"deploy_ticket"})

    env_obj = {
        entity_watch_poller.COMMAND_WATCH_ADAPTERS_ENV_VAR: json.dumps(
            {"change_request": {"argv": [sys.executable, "-c", "print('{}')"], "timeout_seconds": 3}}
        )
    }
    poller = entity_watch_poller.EntityWatchPoller.from_env(env=env_obj)
    assert len(poller.adapters) == 1
    assert poller.adapters[0].supports(entity_watch.EntityWatch.from_mapping(_make_watch()))

    # Invalid configs fail fast with CommandWatchConfigError.
    for bad in [
        {"entity_kind": "", "argv": [sys.executable]},
        {"entity_kind": "cr", "argv": "not-a-list"},
        {"entity_kind": "cr", "argv": []},
        {"entity_kind": "cr", "argv": [sys.executable], "timeout_seconds": 0},
        {"entity_kind": "cr", "argv": [sys.executable], "timeout_seconds": True},
        {"entity_kind": "cr", "argv": [sys.executable], "source_kind": "unknown_source"},
        {"entity_kind": "cr", "argv": [sys.executable], "env_passthrough": ["BAD=NAME"]},
    ]:
        with pytest.raises(entity_watch_poller.CommandWatchConfigError):
            entity_watch_poller.CommandWatchAdapterConfig.from_mapping(bad)

    with pytest.raises(entity_watch_poller.CommandWatchConfigError):
        entity_watch_poller.load_command_watch_adapters_from_env(
            {entity_watch_poller.COMMAND_WATCH_ADAPTERS_ENV_VAR: "{bad json"}
        )


# --- 2. Context passing, secret env isolation, and valid JSON snapshot parsing ---


def test_command_adapter_passes_context_without_shell_or_secret_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOPER_HOST_SECRET_API_KEY", "sk-never-leak-this")
    monkeypatch.setenv("ALLOWED_OPERATOR_FLAG", "yes-safe")

    script = (
        "import json, os, sys; "
        "ctx = json.loads(sys.stdin.read()); "
        "out = {"
        "'state': 'OPEN', "
        "'fingerprint': 'rev-2', "
        "'failing_checks': ['lint', 'unit'], "
        "'comments': [{'id': 'c-1', 'author': 'alice', 'is_bot': False, 'body': 'Please fix.'}], "
        "'latest_actor': {'login': 'alice', 'is_bot': False}, "
        "'summary': {"
        "  'arg_ref': sys.argv[1], "
        "  'arg_watch_id': sys.argv[2], "
        "  'stdin_ref': ctx['entity_ref'], "
        "  'env_ref': os.environ.get('LOOPER_WATCH_ENTITY_REF'), "
        "  'env_allowed': os.environ.get('ALLOWED_OPERATOR_FLAG'), "
        "  'env_secret_present': 'LOOPER_HOST_SECRET_API_KEY' in os.environ, "
        "  'env_extra': os.environ.get('ADAPTER_MODE')"
        "}"
        "}; "
        "print(json.dumps(out))"
    )
    # Metacharacters in entity_ref must be passed literally without shell interpretation.
    tricky_ref = "org/repo!42; echo SHOULD_NOT_RUN"
    watch = entity_watch.EntityWatch.from_mapping(_make_watch(entity_ref=tricky_ref))
    adapter = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(script, "{entity_ref}", "{watch_id}"),
        env_passthrough=("ALLOWED_OPERATOR_FLAG",),
        extra_env={"ADAPTER_MODE": "strict"},
    )

    snapshot = asyncio.run(adapter.fetch_snapshot(watch))
    assert snapshot.state == "OPEN"
    assert snapshot.fingerprint == "rev-2"
    assert snapshot.failing_checks == ("lint", "unit")
    assert len(snapshot.comments) == 1 and snapshot.comments[0]["author"] == "alice"
    assert snapshot.latest_actor == "alice" and snapshot.latest_actor_is_bot is False
    assert snapshot.extra["arg_ref"] == tricky_ref
    assert snapshot.extra["arg_watch_id"] == "ew-cmd-1"
    assert snapshot.extra["stdin_ref"] == tricky_ref
    assert snapshot.extra["env_ref"] == tricky_ref
    assert snapshot.extra["env_allowed"] == "yes-safe"
    assert snapshot.extra["env_secret_present"] is False
    assert snapshot.extra["env_extra"] == "strict"


# --- 3. Typed errors: non-zero exit, timeout, invalid JSON ---


def test_command_adapter_raises_typed_error_on_nonzero_exit() -> None:
    script = "import sys; sys.stderr.write('boom token=ghp_123456789012345678901234567890123456\\n'); sys.exit(2)"
    adapter = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(script),
    )
    watch = entity_watch.EntityWatch.from_mapping(_make_watch())
    with pytest.raises(entity_watch_poller.CommandWatchExecutionError) as exc_info:
        asyncio.run(adapter.fetch_snapshot(watch))
    assert exc_info.value.code == "command_exit_error"
    assert exc_info.value.returncode == 2
    assert "boom" in exc_info.value.stderr_excerpt
    assert "ghp_123456789012345678901234567890123456" not in exc_info.value.stderr_excerpt


def test_command_adapter_raises_typed_error_on_timeout() -> None:
    script = "import time; time.sleep(10)"
    adapter = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(script),
        timeout_seconds=0.2,
    )
    watch = entity_watch.EntityWatch.from_mapping(_make_watch())
    with pytest.raises(entity_watch_poller.CommandWatchTimeoutError) as exc_info:
        asyncio.run(adapter.fetch_snapshot(watch))
    assert exc_info.value.code == "command_timeout"


@pytest.mark.parametrize(
    "stdout_code",
    [
        "print('not-json')",
        "print('')",
        "print('[1, 2, 3]')",
        "import json; print(json.dumps({'state': 'OPEN', 'failing_checks': 'not-a-list'}))",
    ],
)
def test_command_adapter_raises_typed_error_on_invalid_json(stdout_code: str) -> None:
    adapter = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(stdout_code),
    )
    watch = entity_watch.EntityWatch.from_mapping(_make_watch())
    with pytest.raises(entity_watch_poller.CommandWatchOutputError) as exc_info:
        asyncio.run(adapter.fetch_snapshot(watch))
    assert exc_info.value.code == "invalid_json_output"


# --- 4. Integration with EntityWatchPoller: backoff, 3-strike breaker, human takeover, 409 drift ---


def test_command_adapter_poller_backoff_and_three_strike_circuit_breaker(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_memory_store(monkeypatch, [_make_watch(max_attempts=3)])
    base_time = datetime(2026, 12, 16, 5, 0, 0, tzinfo=timezone.utc)
    clock_now = [base_time]

    failing_adapter = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd("import sys; sys.stderr.write('service unavailable'); sys.exit(1)"),
    )
    poller = entity_watch_poller.EntityWatchPoller(
        adapters=[failing_adapter],
        clock=lambda: clock_now[0],
    )

    async def run_strikes():
        # Strike 1: attempt_count=1, watching, backoff 180 -> 360
        r1 = await poller.poll_now(force=True)
        # Strike 2: attempt_count=2, watching, backoff 360 -> 720
        clock_now[0] = base_time + timedelta(minutes=10)
        r2 = await poller.poll_now(force=True)
        # Strike 3: attempt_count=3 >= max_attempts -> CIRCUIT_BROKEN + escalate_to_gate + schedule cleared
        clock_now[0] = base_time + timedelta(minutes=30)
        r3 = await poller.poll_now(force=True)
        # Sweep 4: circuit_broken watch is inactive -> skipped without invoking adapter
        clock_now[0] = base_time + timedelta(hours=2)
        r4 = await poller.poll_now(force=True)
        return r1, r2, r3, r4

    r1, r2, r3, r4 = asyncio.run(run_strikes())
    assert r1["errors"] == 1
    assert r1["results"][0]["state"] == entity_watch.WatchState.WATCHING.value
    assert r1["results"][0]["next_interval_seconds"] == 360.0
    assert r1["results"][0]["reason"] == "command_exit_error"

    assert r2["errors"] == 1
    assert r2["results"][0]["state"] == entity_watch.WatchState.WATCHING.value
    assert r2["results"][0]["next_interval_seconds"] == 720.0

    assert r3["errors"] == 1
    assert r3["results"][0]["state"] == entity_watch.WatchState.CIRCUIT_BROKEN.value
    assert r3["results"][0]["reason"] == "circuit_broken:command_exit_error"
    assert r3["results"][0]["next_interval_seconds"] is None
    assert store["ew-cmd-1"]["state"] == entity_watch.WatchState.CIRCUIT_BROKEN.value
    assert store["ew-cmd-1"]["attempt_count"] == 3
    assert store["ew-cmd-1"]["metadata"]["circuit_breaker_tripped"] is True
    assert store["ew-cmd-1"]["metadata"]["escalate_to_gate"] is True
    assert "next_poll_at" not in store["ew-cmd-1"]["metadata"]

    assert r4["polled"] == 0 and r4["errors"] == 0 and r4["skipped"] == 1


def test_command_adapter_poller_events_drift_gate_and_human_takeover(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _install_memory_store(
        monkeypatch,
        [
            _make_watch(
                last_fingerprint="rev-1",
                metadata={"poll_interval_seconds": 720.0, "detect_human_activity": True},
            )
        ],
    )
    dispatched: list[inbound_bus.InboundEvent] = []

    async def fake_process(event: inbound_bus.InboundEvent, **kwargs):
        dispatched.append(event)
        return _fake_dispatch_result(event)

    monkeypatch.setattr(inbound_bus, "process_inbound_event", fake_process)
    now = datetime(2026, 12, 16, 6, 0, 0, tzinfo=timezone.utc)

    # 1. Poll with new failing check + allowlisted bot comment + non-allowlisted bot noise + new fingerprint.
    snap_changed = {
        "state": "OPEN",
        "fingerprint": "rev-2",
        "failing_checks": ["integration-tests"],
        "comments": [
            {"id": "c-noise", "author": "noise[bot]", "is_bot": True, "body": "Ignored bot"},
            {"id": "c-trusted", "author": "trusted-ci[bot]", "is_bot": True, "body": "Build failed"},
        ],
        "latest_actor": {"login": "looper-bot", "is_bot": True},
    }
    adapter_changed = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(f"import json; print(json.dumps({snap_changed!r}))"),
    )
    poller = entity_watch_poller.EntityWatchPoller(adapters=[adapter_changed], clock=lambda: now)
    res1 = asyncio.run(poller.poll_now(force=True))

    assert res1["polled"] == 1 and res1["changed"] == 1
    assert res1["results"][0]["next_interval_seconds"] == 180.0
    assert res1["results"][0]["dispatched_events"] == 2
    assert len(dispatched) == 2
    assert all(ev.source_kind is inbound_bus.SourceKind.WEBHOOK for ev in dispatched)
    assert store["ew-cmd-1"]["last_fingerprint"] == "rev-2"

    # 2. 409 Fingerprint Drift Gate catches that remote fingerprint moved from rev-1 to rev-2.
    with pytest.raises(entity_watch.FingerprintDriftError) as drift:
        entity_watch.verify_action_fingerprint(store["ew-cmd-1"], "rev-1")
    assert drift.value.code == "fingerprint_drifted"
    assert drift.value.actual_fingerprint == "rev-2"

    # 3. Human takeover update pauses the watch automatically.
    snap_human = {
        "state": "OPEN",
        "fingerprint": "rev-3",
        "latest_actor": {"login": "bob", "is_bot": False},
    }
    adapter_human = entity_watch_poller.CommandEntityWatchAdapter(
        entity_kinds="change_request",
        argv=_py_cmd(f"import json; print(json.dumps({snap_human!r}))"),
    )
    poller2 = entity_watch_poller.EntityWatchPoller(
        adapters=[adapter_human],
        clock=lambda: now + timedelta(minutes=5),
    )
    res2 = asyncio.run(poller2.poll_now(force=True))
    assert res2["paused"] == 1
    assert res2["results"][0]["status"] == "human_takeover_paused"
    assert store["ew-cmd-1"]["state"] == entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value
    assert store["ew-cmd-1"]["human_takeover"] is True
    assert store["ew-cmd-1"]["metadata"]["human_takeover_actor"] == "bob"
