"""Tests for autonomous EntityWatch exponential-backoff poller, v1 API, and PR auto-enroll."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, entity_watch, entity_watch_poller, inbound_bus, mobile_auth, task_git_pr
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import entity_watch_polling as polling_domain
from looper.agents.v1_domains import task_git_pr as task_git_pr_domain
from looper.db import digital_employee_autonomy as db_autonomy


def _make_watch(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "watch_id": "ew-100",
        "manager_id": "manager",
        "entity_kind": "github_pr",
        "entity_ref": "acme/widget#42",
        "state": entity_watch.WatchState.WATCHING.value,
        "last_fingerprint": "sha-initial",
        "attempt_count": 0,
        "max_attempts": 3,
        "human_takeover": False,
        "bot_allowlist": [],
        "metadata": {},
        "updated_at": "2026-12-16T00:00:00+00:00",
        "created_at": "2026-12-16T00:00:00+00:00",
    }
    base.update(overrides)
    return base


def _make_snapshot(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "state": "OPEN",
        "headRefOid": "sha-initial",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [],
        "latestReviews": [],
        "comments": [],
        "commits": [],
    }
    base.update(overrides)
    return base


def _install_memory_watch_store(monkeypatch: pytest.MonkeyPatch, initial_watches: list[dict[str, Any]]):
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
        wid = kwargs.get("watch_id")
        if not wid:
            for existing_id, existing in store.items():
                if (
                    existing["manager_id"] == kwargs["manager_id"]
                    and existing["entity_kind"] == kwargs["entity_kind"]
                    and existing["entity_ref"] == kwargs["entity_ref"]
                ):
                    wid = existing_id
                    break
        wid = wid or f"ew-{len(store) + 1}"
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


def _fake_dispatch_result(event: inbound_bus.InboundEvent, *, decision: inbound_bus.EventDecision = inbound_bus.EventDecision.DISPATCHED):
    return inbound_bus.InboundDispatchResult(
        decision=decision,
        deduped=False,
        event_record={"event_id": "evt-1", "dedupe_key": event.dedupe_key},
        routed_manager_id=event.routed_manager_id,
        watch=None,
        effective_capabilities=("chat", "github.read"),
        reason="dispatched",
    )


# --- 1. Reference parsing & pure exponential backoff ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme/widget#42", ("acme/widget", 42)),
        ("  acme/widget#7  ", ("acme/widget", 7)),
        ("my-org/repo.name_1#999", ("my-org/repo.name_1", 999)),
        ("https://github.com/acme/widget/pull/42", ("acme/widget", 42)),
        ("https://github.com/acme/widget/pull/42/", ("acme/widget", 42)),
        ("https://github.com/acme/widget/pull/42#discussion_r123", ("acme/widget", 42)),
        ("https://github.com/acme/widget/pull/42?w=1", ("acme/widget", 42)),
    ],
)
def test_parse_github_pr_ref_valid(raw: str, expected: tuple[str, int]):
    assert entity_watch_poller.parse_github_pr_ref(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "acme/widget#0",
        "acme/widget#-5",
        "acme/widget#abc",
        "acme/widget",
        "../widget#1",
        "acme/..#1",
        "acme/widget/extra#1",
        "http://github.com/acme/widget/pull/1",
        "https://example.com/acme/widget/pull/1",
        "https://github.com/acme/widget/issues/1",
        "acme/widget#1 extra",
    ],
)
def test_parse_github_pr_ref_rejects_malformed(raw: str):
    assert entity_watch_poller.parse_github_pr_ref(raw) is None


def test_exponential_backoff_progression_and_reset(monkeypatch):
    # Pure function progression: 180 -> 360 -> 720 -> 1440 -> 2880 -> 3600 -> 3600 -> reset 180
    interval = entity_watch_poller.INITIAL_INTERVAL_SECONDS
    observed = [interval]
    for _ in range(6):
        interval = entity_watch_poller.next_backoff_interval(interval, changed=False)
        observed.append(interval)
    assert observed == [180.0, 360.0, 720.0, 1440.0, 2880.0, 3600.0, 3600.0]
    assert entity_watch_poller.next_backoff_interval(interval, changed=True) == 180.0
    assert entity_watch_poller.next_backoff_interval(float("nan"), changed=False) == 180.0
    assert entity_watch_poller.next_backoff_interval(-10.0, changed=False) == 180.0

    # End-to-end stateful progression across consecutive poll_watch_once calls
    store = _install_memory_watch_store(monkeypatch, [_make_watch()])
    dispatched: list[inbound_bus.InboundEvent] = []

    async def fake_process(event, **kwargs):
        dispatched.append(event)
        return _fake_dispatch_result(event)

    monkeypatch.setattr(inbound_bus, "process_inbound_event", fake_process)
    base_time = datetime(2026, 12, 16, 1, 0, 0, tzinfo=timezone.utc)
    unchanged_snap = _make_snapshot()

    async def run_sequence():
        intervals: list[float] = []
        for idx in range(6):
            res = await entity_watch_poller.poll_watch_once(
                store["ew-100"],
                fetcher=lambda repo, num: unchanged_snap,
                now=base_time + timedelta(hours=idx),
            )
            assert res["status"] == "unchanged"
            assert res["changed"] is False
            intervals.append(res["next_interval_seconds"])

        # Actionable failing check resets interval immediately to 180s.
        changed_snap = _make_snapshot(
            statusCheckRollup=[{"name": "unit-tests", "conclusion": "FAILURE"}],
        )
        reset_res = await entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: changed_snap,
            now=base_time + timedelta(hours=7),
        )
        return intervals, reset_res

    intervals, reset_res = asyncio.run(run_sequence())
    assert intervals == [360.0, 720.0, 1440.0, 2880.0, 3600.0, 3600.0]
    assert reset_res["status"] == "changed"
    assert reset_res["next_interval_seconds"] == 180.0
    assert reset_res["dispatched_events"] == 1
    assert len(dispatched) == 1
    assert store["ew-100"]["metadata"]["poll_interval_seconds"] == 180.0


# --- 2. MERGED / CLOSED auto-resolution ---


@pytest.mark.parametrize("pr_state", ["MERGED", "CLOSED"])
def test_merged_and_closed_auto_resolves_and_stops_polling(monkeypatch, pr_state: str):
    watch = _make_watch(
        metadata={
            "poll_interval_seconds": 720.0,
            "next_poll_at": "2026-12-16T01:00:00+00:00",
        }
    )
    store = _install_memory_watch_store(monkeypatch, [watch])
    fetch_calls: list[tuple[str, int]] = []

    def fetcher(repo: str, num: int):
        fetch_calls.append((repo, num))
        return _make_snapshot(state=pr_state, headRefOid="sha-final")

    now = datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc)
    poller = entity_watch_poller.EntityWatchPoller(fetcher=fetcher, clock=lambda: now)

    async def run_flow():
        first = await poller.poll_now(force=False)
        second = await poller.poll_now(force=True)
        return first, second

    first, second = asyncio.run(run_flow())
    assert first["polled"] == 1
    assert first["resolved"] == 1
    assert first["results"][0]["status"] == "resolved"
    assert first["results"][0]["state"] == entity_watch.WatchState.RESOLVED.value
    assert store["ew-100"]["state"] == entity_watch.WatchState.RESOLVED.value
    assert "poll_interval_seconds" not in store["ew-100"]["metadata"]
    assert "next_poll_at" not in store["ew-100"]["metadata"]
    assert store["ew-100"]["metadata"]["resolved_pr_state"] == pr_state

    # Second sweep must NOT poll the resolved watch at all.
    assert second["polled"] == 0
    assert second["skipped"] == 1
    assert len(fetch_calls) == 1


# --- 3. Human commit takeover ---


def test_human_commit_takeover_pauses_watch_while_agent_commit_continues(monkeypatch):
    watch = _make_watch(
        last_fingerprint="sha-old",
        metadata={
            "detect_human_commits": True,
            "agent_authors": ["looper-agent"],
        },
    )
    store = _install_memory_watch_store(monkeypatch, [watch])
    monkeypatch.setattr(inbound_bus, "process_inbound_event", AsyncMock())

    # 1. Agent author commit does NOT trigger human takeover pause.
    agent_snap = _make_snapshot(
        headRefOid="sha-agent-2",
        commits=[{"oid": "sha-agent-2", "authors": [{"login": "looper-agent"}]}],
    )
    res_agent = asyncio.run(
        entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: agent_snap,
            now=datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc),
        )
    )
    assert res_agent["status"] == "changed"
    assert store["ew-100"]["state"] == entity_watch.WatchState.WATCHING.value
    assert store["ew-100"]["last_fingerprint"] == "sha-agent-2"

    # 2. Human author commit DOES pause the watch via record_human_activity.
    human_snap = _make_snapshot(
        headRefOid="sha-human-3",
        commits=[{"oid": "sha-human-3", "authors": [{"login": "alice"}]}],
    )
    res_human = asyncio.run(
        entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: human_snap,
            now=datetime(2026, 12, 16, 2, 5, 0, tzinfo=timezone.utc),
        )
    )
    assert res_human["status"] == "human_takeover_paused"
    assert res_human["state"] == entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value
    assert res_human["next_interval_seconds"] is None
    assert store["ew-100"]["state"] == entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED.value
    assert store["ew-100"]["human_takeover"] is True
    assert store["ew-100"]["metadata"]["human_takeover_actor"] == "alice"
    assert "next_poll_at" not in store["ew-100"]["metadata"]


# --- 4. Actionable CI failures & comment/bot filtering ---


def test_failing_checks_and_comment_bot_allowlist_dispatch(monkeypatch):
    watch = _make_watch(
        bot_allowlist=["trusted-review[bot]"],
        metadata={"poll_interval_seconds": 720.0},
    )
    store = _install_memory_watch_store(monkeypatch, [watch])
    dispatched: list[inbound_bus.InboundEvent] = []

    async def fake_process(event: inbound_bus.InboundEvent, **kwargs):
        dispatched.append(event)
        return _fake_dispatch_result(event)

    monkeypatch.setattr(inbound_bus, "process_inbound_event", fake_process)
    now = datetime(2026, 12, 16, 3, 0, 0, tzinfo=timezone.utc)

    # First: only non-allowlisted bot comment arrives -> ignored, backoff continues (720 -> 1440).
    noisy_bot_snap = _make_snapshot(
        comments=[
            {
                "id": "c-bot-noise",
                "author": {"login": "noisy-linter[bot]", "type": "Bot"},
                "body": "Coverage report uploaded.",
            }
        ]
    )
    res_noise = asyncio.run(
        entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: noisy_bot_snap,
            now=now,
        )
    )
    assert res_noise["status"] == "unchanged"
    assert res_noise["dispatched_events"] == 0
    assert res_noise["next_interval_seconds"] == 1440.0
    assert dispatched == []

    # Second: failing check + human review + allowlisted bot comment -> all 3 dispatched, backoff resets to 180s.
    actionable_snap = _make_snapshot(
        statusCheckRollup=[
            {"name": "lint", "conclusion": "SUCCESS"},
            {"name": "pytest", "conclusion": "FAILURE"},
        ],
        latestReviews=[
            {
                "id": "rev-human-1",
                "author": {"login": "bob"},
                "state": "CHANGES_REQUESTED",
                "body": "Please add a timeout guard.",
            }
        ],
        comments=[
            {
                "id": "c-bot-noise",
                "author": {"login": "noisy-linter[bot]", "type": "Bot"},
                "body": "Coverage report uploaded.",
            },
            {
                "id": "c-bot-allowed",
                "author": {"login": "trusted-review[bot]", "type": "Bot"},
                "body": "Potential nil dereference on line 42.",
            },
        ],
    )
    res_action = asyncio.run(
        entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: actionable_snap,
            now=now + timedelta(minutes=30),
        )
    )
    assert res_action["status"] == "changed"
    assert res_action["dispatched_events"] == 3
    assert res_action["next_interval_seconds"] == 180.0
    assert len(dispatched) == 3
    authors = [ev.author_id for ev in dispatched]
    assert "github-ci" in authors
    assert "bob" in authors
    assert "trusted-review[bot]" in authors
    assert all(ev.source_kind is inbound_bus.SourceKind.GITHUB for ev in dispatched)
    assert all(ev.entity_ref == "acme/widget#42" for ev in dispatched)

    # Third: re-polling identical snapshot produces zero duplicate dispatches and doubles backoff to 360s.
    dispatched.clear()
    res_repeat = asyncio.run(
        entity_watch_poller.poll_watch_once(
            store["ew-100"],
            fetcher=lambda repo, num: actionable_snap,
            now=now + timedelta(minutes=35),
        )
    )
    assert res_repeat["status"] == "unchanged"
    assert res_repeat["dispatched_events"] == 0
    assert res_repeat["next_interval_seconds"] == 360.0
    assert dispatched == []


def test_poller_zero_overhead_when_empty_and_respects_due_schedule(monkeypatch):
    # 0 active watches -> fetcher never called.
    _install_memory_watch_store(monkeypatch, [])
    called = False

    def fail_if_called(repo: str, num: int):
        nonlocal called
        called = True
        return _make_snapshot()

    poller = entity_watch_poller.EntityWatchPoller(fetcher=fail_if_called)
    empty_res = asyncio.run(poller.poll_now())
    assert empty_res["polled"] == 0
    assert empty_res["results"] == []
    assert called is False

    # Future next_poll_at skipped when force=False, polled when force=True.
    now = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)
    future_watch = _make_watch(
        metadata={"next_poll_at": (now + timedelta(minutes=10)).isoformat(), "poll_interval_seconds": 360.0}
    )
    _install_memory_watch_store(monkeypatch, [future_watch])
    fetch_count = 0

    def counting_fetcher(repo: str, num: int):
        nonlocal fetch_count
        fetch_count += 1
        return _make_snapshot()

    poller2 = entity_watch_poller.EntityWatchPoller(fetcher=counting_fetcher, clock=lambda: now)
    not_due = asyncio.run(poller2.poll_now(force=False))
    assert not_due["polled"] == 0
    assert not_due["skipped"] == 1
    assert not_due["results"][0]["reason"] == "not_due"
    assert fetch_count == 0

    forced = asyncio.run(poller2.poll_now(force=True))
    assert forced["polled"] == 1
    assert fetch_count == 1


def test_poller_skips_non_pr_and_malformed_refs(monkeypatch):
    _install_memory_watch_store(monkeypatch, [])
    non_pr = _make_watch(entity_kind="incident", entity_ref="INC-999")
    bad_ref = _make_watch(entity_kind="github_pr", entity_ref="not-a-valid-ref")

    res_non_pr = asyncio.run(entity_watch_poller.poll_watch_once(non_pr))
    assert res_non_pr["status"] == "skipped"
    assert res_non_pr["reason"] == "unsupported_entity_kind"

    res_bad = asyncio.run(entity_watch_poller.poll_watch_once(bad_ref))
    assert res_bad["status"] == "skipped"
    assert res_bad["reason"] == "invalid_github_pr_ref"


# --- 5. v1 API schema, mobile read-only guard, and handler ---


def test_watches_poll_operation_schema_and_mobile_read_only_denial(monkeypatch):
    op = api_v1.find("POST", "/api/v1/digital_employees/watches_poll")
    assert op is not None
    assert op.operation_id == "digital_employees.watches_poll"
    assert op.operator_only is True
    assert op.risk == "write"
    assert op.level is ActionLevel.INSIDE
    assert op.request["additionalProperties"] is False
    assert op.result["additionalProperties"] is False
    assert "digital_employees.watches_poll" in mobile_auth._READ_ONLY_DENIED_OPS
    assert mobile_auth.is_read_only_allowed(op) is False

    # Validate handler invocation via server._entity_watch_poller and 404 on unknown watch_id.
    store = _install_memory_watch_store(monkeypatch, [_make_watch()])
    fake_server = type(
        "FakeServer",
        (),
        {
            "_entity_watch_poller": entity_watch_poller.EntityWatchPoller(
                fetcher=lambda repo, num: _make_snapshot()
            )
        },
    )()

    result = asyncio.run(polling_domain.run(fake_server, op, {"force": True}, api_v1.OPERATOR, {}))
    assert api_v1.validate_arguments(op.result, result) == result
    assert result["polled"] == 1
    assert result["results"][0]["watch_id"] == "ew-100"
    assert store["ew-100"]["metadata"]["poll_interval_seconds"] == 360.0

    with pytest.raises(PublicOpError) as not_found:
        asyncio.run(polling_domain.run(fake_server, op, {"watch_id": "ew-missing"}, api_v1.OPERATOR, {}))
    assert not_found.value.code is ErrorCode.NOT_FOUND


# --- 6. tasks.pr_create auto-enroll watch ---


def test_tasks_pr_create_auto_enrolls_entity_watch(monkeypatch):
    pr_op = api_v1.find("POST", "/api/v1/tasks/pr_create")
    assert pr_op is not None
    assert "watch" in pr_op.request["properties"]
    assert pr_op.request["properties"]["watch"]["default"] is True

    created_url = "https://github.com/acme/widget/pull/128"
    monkeypatch.setattr(
        task_git_pr,
        "create_pr",
        AsyncMock(return_value={"ok": True, "url": created_url, "number": 128, "error": None}),
    )
    upsert_mock = AsyncMock(return_value={"watch_id": "ew-auto"})
    monkeypatch.setattr(db_autonomy, "upsert_watch", upsert_mock)

    # 1. Default watch=True auto-enrolls the created PR.
    res_default = asyncio.run(
        task_git_pr_domain.run(
            None,
            pr_op,
            {"task_id": "task-1", "title": "Add poller"},
            api_v1.OPERATOR,
            {},
        )
    )
    assert res_default["ok"] is True
    assert res_default["url"] == created_url
    upsert_mock.assert_awaited_once_with(
        manager_id="manager",
        entity_kind="github_pr",
        entity_ref="acme/widget#128",
        metadata={"task_id": "task-1", "pr_url": created_url},
    )

    # 2. Explicit watch=False opts out of auto-enrollment.
    upsert_mock.reset_mock()
    res_opt_out = asyncio.run(
        task_git_pr_domain.run(
            None,
            pr_op,
            {"task_id": "task-1", "title": "Add poller", "watch": False},
            api_v1.OPERATOR,
            {},
        )
    )
    assert res_opt_out["ok"] is True
    upsert_mock.assert_not_awaited()

    # 3. DB error during auto-enroll never fails tasks.pr_create.
    failing_upsert = AsyncMock(side_effect=RuntimeError("db unavailable"))
    monkeypatch.setattr(db_autonomy, "upsert_watch", failing_upsert)
    res_tolerant = asyncio.run(
        task_git_pr_domain.run(
            None,
            pr_op,
            {"task_id": "task-1", "title": "Add poller", "watch": True},
            api_v1.OPERATOR,
            {},
        )
    )
    assert res_tolerant["ok"] is True
    assert res_tolerant["url"] == created_url
    failing_upsert.assert_awaited_once()
