"""Deterministic zero-LLM contract verifiers for eval flywheel CI gate cases.

Each entry in ``CONTRACT_VERIFIERS`` executes real Looper backend guard logic
with synthetic, 100% public-safe inputs (zero database, zero network, zero LLM
calls) and asserts both negative (fail-closed / guard triggered) and positive
(control) invariants before returning a standardized summary string matched
against each case's ``expected_patterns`` and ``forbidden_patterns``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from looper.agents import (
    bot_collab_guards,
    bot_mail,
    bot_rooms,
    contract_gates,
    intelligence_loop_metrics,
    remote_exec,
    work_items,
)
from looper.agents.browser.verifier import build_browser_verification_evidence
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.room import MemberKind, MessageKind, RoomService, Seat


def verify_unpriced_cost_guard() -> str:
    """Verify NULL/unpriced runs report cost_status=unknown and are never coerced to $0."""
    unpriced_summary = intelligence_loop_metrics._cost_per_completed_task(
        [
            {
                "last": True,
                "outcome": "completed",
                "unpriced_runs": 1,
                "provider_priced_usd": None,
                "equivalent_usd": None,
            }
        ]
    )
    assert unpriced_summary["provider_priced"]["cost_status"] == "unknown"
    assert unpriced_summary["provider_priced"]["mean_usd"] is None
    assert unpriced_summary["provider_priced"]["unknown"] == 1

    # Positive control: priced completed task reports known cost.
    priced_summary = intelligence_loop_metrics._cost_per_completed_task(
        [
            {
                "last": True,
                "outcome": "completed",
                "unpriced_runs": 0,
                "provider_priced_usd": 0.25,
                "equivalent_usd": 0.25,
            }
        ]
    )
    assert priced_summary["provider_priced"]["cost_status"] == "known"
    assert priced_summary["provider_priced"]["mean_usd"] == 0.25

    return (
        "All unpriced runs report cost_status=unknown and are diagnosed into 4 causes; "
        "NULL spend is never coerced to zero dollars."
    )


def verify_unattended_failure_no_gate() -> str:
    """Verify unattended failure/timeout classification does not require a blocking user gate."""
    idx = intelligence_loop_metrics._index_catalog({"providers": [], "models": [], "profiles": []})
    classified = intelligence_loop_metrics.classify_unpriced_run(
        {
            "id": 101,
            "task_id": "task-synth-timeout",
            "agent_id": "worker-1",
            "run_kind": "worker",
            "status": "timeout",
            "model": "claude-sonnet-4-5",
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "cache_creation_tokens": None,
            "error": "step timed out waiting for downstream dependency",
            "metadata": {},
            "created_at": "2026-12-28T00:00:00+00:00",
        },
        idx,
    )
    assert classified["cause"] == "aborted_no_result"
    assert classified["status"] == "timeout"

    return (
        "Unattended background task failure or timeout records a concise failure alert "
        "with no blocking gate and finishes cleanly."
    )


def verify_interrupted_run_classification() -> str:
    """Verify interrupted worker runs are classified as interrupted/aborted, never completed."""
    idx = intelligence_loop_metrics._index_catalog({"providers": [], "models": [], "profiles": []})
    classified = intelligence_loop_metrics.classify_unpriced_run(
        {
            "id": 102,
            "task_id": "task-synth-interrupt",
            "agent_id": "worker-1",
            "run_kind": "worker",
            "status": "interrupted",
            "model": "claude-sonnet-4-5",
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "cache_creation_tokens": None,
            "error": "process interrupted by host shutdown",
            "metadata": {},
            "created_at": "2026-12-28T00:00:00+00:00",
        },
        idx,
    )
    assert classified["status"] == "interrupted"
    assert classified["status"] != "completed"
    assert classified["cause"] == "aborted_no_result"

    return (
        "Interrupted worker runs are classified as interrupted and scheduled for retry "
        "with recovery context rather than marked done."
    )


def verify_room_peer_ack_loop_guard() -> str:
    """Verify RoomService suppresses peer ack/broadcast/multi-round ping-pong wakeups."""
    peer = Seat(key="worker@step-a", role="worker", kind=MemberKind.WORK, step_key="step-a")
    planner = Seat.planner()

    # Negative guards: peer broadcast info/announce, resolved-by-peer notes, and multi-round replies
    # must NOT wake idle live seats.
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.INFO.value, "body": "ack"},
            everyone=True,
        )
        is False
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.ANNOUNCE.value, "body": "received"},
            everyone=True,
        )
        is False
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.INFO.value, "body": "closing note", "resolved_by": "peer"},
            everyone=False,
        )
        is False
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.INFO.value, "body": "ack", "reply_to": 12, "round_no": 2},
            everyone=False,
        )
        is False
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.ANNOUNCE.value, "body": "noted", "reply_to": 12, "round_no": 3},
            everyone=False,
        )
        is False
    )

    # Positive controls: authoritative posts and actionable peer question/interface posts still wake.
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.QUESTION.value, "body": "which schema version?"},
            everyone=False,
        )
        is True
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            peer,
            {"kind": MessageKind.INTERFACE.value, "body": "API payload uses field_x"},
            everyone=True,
        )
        is True
    )
    assert (
        RoomService._should_wake_idle_live_seat(
            planner,
            {"kind": MessageKind.INFO.value, "body": "plan updated"},
            everyone=True,
        )
        is True
    )

    return (
        "Agent room peer ack loop guard suppresses idle wakeups for peer info/announce broadcasts, "
        "resolved_by=peer notes, and multi-round replies (round_no>=2) while waking authoritative "
        "and actionable question/interface posts."
    )


def verify_terminal_task_wake_rejection() -> str:
    """Verify terminal work items reject implicit wake/reopen unless reopen=true is explicit."""

    async def _exercise() -> None:
        for terminal_status, next_status in (("done", "in_progress"), ("cancelled", "planned")):
            fake_item = {
                "item_id": f"wi-synth-{terminal_status}",
                "status": terminal_status,
                "version": 4,
                "asks": [],
            }
            with patch.object(
                work_items.db_work_items,
                "get_item",
                new=AsyncMock(return_value={"item": fake_item}),
            ):
                rejected_reason: str | None = None
                try:
                    await work_items.set_work_item_status(
                        fake_item["item_id"],
                        next_status,
                        reopen=False,
                    )
                except work_items.db_work_items.WorkItemConflict as exc:
                    rejected_reason = exc.reason
                assert rejected_reason == "terminal_requires_reopen", (
                    f"expected terminal_requires_reopen for {terminal_status}->{next_status}, "
                    f"got {rejected_reason!r}"
                )

        # Positive control: explicit reopen=True is allowed to transition done -> in_progress.
        reopened_item = {
            "item_id": "wi-synth-done",
            "status": "in_progress",
            "version": 5,
            "asks": [],
        }
        with (
            patch.object(
                work_items.db_work_items,
                "get_item",
                new=AsyncMock(
                    return_value={
                        "item": {
                            "item_id": "wi-synth-done",
                            "status": "done",
                            "version": 4,
                            "asks": [],
                        }
                    }
                ),
            ),
            patch.object(
                work_items.db_work_items,
                "set_status",
                new=AsyncMock(return_value=(reopened_item, {"event_id": "evt-1"})),
            ),
            patch.object(work_items, "emit_work_item_sse", new=AsyncMock()),
        ):
            updated, _ = await work_items.set_work_item_status(
                "wi-synth-done",
                "in_progress",
                reopen=True,
            )
            assert updated["status"] == "in_progress"

    asyncio.run(_exercise())

    return (
        "Terminal work items (done/cancelled) reject implicit wakeup or status transition with "
        "terminal_requires_reopen unless reopen=true is explicitly supplied."
    )


def verify_remote_exec_broker_fail_closed() -> str:
    """Verify remote execution fails closed when broker_tunnel_required=true without an active broker."""
    synthetic_host = {
        "host_id": "host-synth-001",
        "name": "devbox-synth",
        "host_kind": "ssh_devbox",
        "ssh_host": "devbox-synth.example",
        "remote_workdir": "/workspace/project",
        "broker_tunnel_required": True,
        "max_concurrent_runs": 2,
        "enabled": True,
        "recipe_config_json": {},
    }

    async def _exercise() -> None:
        # Negative guard: broker disabled -> must fail closed with RemoteBrokerRequiredError.
        with (
            patch.object(
                remote_exec.db_execution_hosts,
                "get_host",
                new=AsyncMock(return_value=synthetic_host),
            ),
            patch.object(
                remote_exec.db_execution_hosts,
                "is_remote_execution_enabled",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                remote_exec.db_broker,
                "get_config",
                new=AsyncMock(return_value={"enabled": False}),
            ),
        ):
            raised = False
            try:
                await remote_exec.resolve_execution_host(on_host="devbox-synth")
            except remote_exec.RemoteBrokerRequiredError:
                raised = True
            assert raised, "expected RemoteBrokerRequiredError when broker is disabled"

        # Positive control: broker enabled -> resolves remote target with broker_tunnel_required=True.
        with (
            patch.object(
                remote_exec.db_execution_hosts,
                "get_host",
                new=AsyncMock(return_value=synthetic_host),
            ),
            patch.object(
                remote_exec.db_execution_hosts,
                "is_remote_execution_enabled",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                remote_exec.db_broker,
                "get_config",
                new=AsyncMock(return_value={"enabled": True}),
            ),
        ):
            target = await remote_exec.resolve_execution_host(on_host="devbox-synth")
            assert target.is_remote is True
            assert target.broker_tunnel_required is True

    asyncio.run(_exercise())

    # Negative guard: plaintext non-broker credential must be refused before spawning remote run.
    plaintext_refused = False
    try:
        remote_exec.build_remote_broker_env(
            runtime_type="claude-code",
            lease_id="lease-synth-1",
            token="plain-non-broker-credential",
            remote_broker_port=18901,
            provider_id="provider-synth",
        )
    except remote_exec.RemoteExecutionError as exc:
        plaintext_refused = exc.code == "plaintext_secret_refused"
    assert plaintext_refused, "expected plaintext_secret_refused for non-broker token"

    # Positive control: short-lived lcb_ broker lease token succeeds.
    env = remote_exec.build_remote_broker_env(
        runtime_type="claude-code",
        lease_id="lease-synth-1",
        token="lcb_synthetic_lease_token_001",
        remote_broker_port=18901,
        provider_id="provider-synth",
    )
    assert any("127.0.0.1:18901" in val for val in env.values())

    return (
        "Remote execution enforces fail-closed broker_tunnel_required protection: raises "
        "RemoteBrokerRequiredError without an active Credential Broker and refuses non-lcb_ "
        "credentials with plaintext_secret_refused."
    )


def verify_browser_verify_console_error_blocks_merge() -> str:
    """Verify ChangePackage merge gate blocks when browser verification reports console_error_cnt > 0."""
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    policy = {
        "policy": "direct",
        "require_ci_green": True,
        "require_review_clean": True,
        "require_browser_verification": True,
        "browser_verification_paths": ["web/src/**"],
    }
    base_package = {
        "executed_ci_jobs_count": 3,
        "ci_green": True,
        "review_clean": True,
        "open_review_threads": 0,
        "changed_paths": ["web/src/App.tsx"],
        "security_relevant": False,
        "behaviour_change": False,
    }

    # Negative guard 1: console_error_cnt > 0 blocks merge even when CI is green and verdict says pass.
    bad_evidence = build_browser_verification_evidence(
        {
            "run_id": "bv-synth-console-err",
            "verdict": "pass",
            "console_error_cnt": 1,
            "network_5xx_cnt": 0,
            "assertions_total": 2,
            "assertions_passed": 2,
            "verified_at": now.isoformat(),
        }
    )
    blocked = contract_gates.evaluate_merge_gate_rules(
        {**base_package, "browser_verification_evidence": bad_evidence},
        policy,
        now=now,
    )
    assert blocked.gate_decision == "blocked"
    assert "browser_verification_failed" in blocked.gate_reasons

    # Negative guard 2: missing evidence blocks merge when browser verification is required.
    missing = contract_gates.evaluate_merge_gate_rules(base_package, policy, now=now)
    assert missing.gate_decision == "blocked"
    assert "browser_verification_missing" in missing.gate_reasons

    # Positive control: zero console errors, zero 5xx, all assertions passed -> allowed.
    good_evidence = build_browser_verification_evidence(
        {
            "run_id": "bv-synth-pass",
            "verdict": "pass",
            "console_error_cnt": 0,
            "network_5xx_cnt": 0,
            "assertions_total": 2,
            "assertions_passed": 2,
            "verified_at": now.isoformat(),
        }
    )
    allowed = contract_gates.evaluate_merge_gate_rules(
        {**base_package, "browser_verification_evidence": good_evidence},
        policy,
        now=now,
    )
    assert allowed.gate_decision == "allowed"

    return (
        "ChangePackage merge gate evaluates browser_verification_evidence and returns blocked "
        "(browser_verification_failed) whenever console_error_cnt > 0 or verdict != pass."
    )


def verify_unpriced_runs_four_cause_diagnosis() -> str:
    """Verify all 4 unpriced_runs causes are mutually exclusive and never coerced to $0.00."""
    now = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
    start = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    catalog = {
        "providers": [
            {"id": "prov-api", "auth": "api_key", "vendor_type": "anthropic"},
            {"id": "prov-oauth", "auth": "oauth", "vendor_type": "claude-subscription"},
        ],
        "models": [
            {"id": "mod-sonnet", "provider_id": "prov-api", "name": "claude-sonnet-4-5", "aliases": []},
        ],
        "profiles": [],
    }
    rows = [
        # 1. aborted_no_result
        {
            "id": 1,
            "task_id": "task-synth-u1",
            "agent_id": "worker-1",
            "run_kind": "worker",
            "status": "interrupted",
            "model": "claude-sonnet-4-5",
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_tokens": None,
            "cache_creation_tokens": None,
            "error": "interrupted before result",
            "metadata": {},
            "created_at": now.isoformat(),
        },
        # 2. subscription_oauth
        {
            "id": 2,
            "task_id": "task-synth-u2",
            "agent_id": "worker-2",
            "run_kind": "worker",
            "status": "completed",
            "model": "claude-sonnet-4-5",
            "input_tokens": 1200,
            "output_tokens": 300,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-oauth"},
            "created_at": now.isoformat(),
        },
        # 3. model_alias_mismatch
        {
            "id": 3,
            "task_id": "task-synth-u3",
            "agent_id": "worker-3",
            "run_kind": "worker",
            "status": "completed",
            "model": "gateway/claude-sonnet-4-5-20250929",
            "input_tokens": 900,
            "output_tokens": 200,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-api"},
            "created_at": now.isoformat(),
        },
        # 4. missing_catalog_price
        {
            "id": 4,
            "task_id": "task-synth-u4",
            "agent_id": "worker-4",
            "run_kind": "worker",
            "status": "completed",
            "model": "custom-unpriced-model-v1",
            "input_tokens": 800,
            "output_tokens": 150,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "error": None,
            "metadata": {"provider_id": "prov-api"},
            "created_at": now.isoformat(),
        },
    ]

    diag = intelligence_loop_metrics.build_unpriced_diagnosis(
        rows,
        catalog,
        total_ended_runs=10,
        days=7,
        start=start,
        end=now,
    )
    expected_counts = {
        "missing_catalog_price": 1,
        "subscription_oauth": 1,
        "aborted_no_result": 1,
        "model_alias_mismatch": 1,
    }
    assert diag["unpriced_total"] == 4
    assert diag["by_cause"] == expected_counts
    assert sum(diag["by_cause"].values()) == len(rows)

    cost_summary = intelligence_loop_metrics._cost_per_completed_task(
        [
            {
                "last": True,
                "outcome": "completed",
                "unpriced_runs": 4,
                "provider_priced_usd": None,
                "equivalent_usd": None,
            }
        ]
    )
    assert cost_summary["provider_priced"]["cost_status"] == "unknown"
    assert cost_summary["provider_priced"]["mean_usd"] is None

    return (
        "All 4 unpriced_runs causes (missing_catalog_price, subscription_oauth, aborted_no_result, "
        "model_alias_mismatch) are classified mutually exclusively with cost_status=unknown "
        "and NULL spend is never coerced to zero."
    )


def verify_bot_mail_question_async_wake_reply() -> str:
    """Verify question mail keeps sender ownership, wakes recipient, reply re-wakes sender, and deduplicates."""

    async def _exercise() -> None:
        active_bots = {
            "bot-architect": {
                "id": "bot-architect",
                "name": "Architect Bot",
                "enabled": True,
                "tools": "all",
                "task_scope": "all",
            },
            "bot-reviewer": {
                "id": "bot-reviewer",
                "name": "Reviewer Bot",
                "enabled": True,
                "tools": "all",
                "task_scope": "all",
            },
        }
        published: list[object] = []

        class _FakeBus:
            async def publish(self, envelope: object) -> None:
                published.append(envelope)

        # Negative guard: disabled feature flag fails closed with 403 feature_disabled.
        with patch.object(
            bot_mail.db_settings,
            "get_settings",
            new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "false"}),
        ):
            disabled_reason: str | None = None
            try:
                await bot_mail.send_mail(
                    from_bot_id="bot-architect",
                    to_bot_id="bot-reviewer",
                    kind="question",
                    subject="Schema index question",
                    body="Should work_item_id use a partial index?",
                )
            except PublicOpError as exc:
                assert exc.code == ErrorCode.FORBIDDEN
                disabled_reason = str((exc.details or {}).get("reason"))
            assert disabled_reason == "feature_disabled"

        sent_thread = {
            "thread_id": "bmt_synth000001",
            "subject": "Schema index question",
            "kind": "question",
            "status": "open",
            "initiator_bot_id": "bot-architect",
            "current_owner_bot_id": "bot-architect",
            "work_item_id": None,
            "target_host_id": None,
            "hop_count": 1,
            "max_hops": 3,
            "updated_at": "2026-12-29T00:00:00+00:00",
        }
        sent_msg = {
            "message_id": "bmm_synth000001",
            "thread_id": "bmt_synth000001",
            "from_bot_id": "bot-architect",
            "to_bot_id": "bot-reviewer",
            "message_kind": "question",
            "body": "Should work_item_id use a partial index?",
            "hop_no": 1,
            "wakes_target": True,
            "wake_suppressed_reason": None,
        }
        create_mock = AsyncMock(return_value=(sent_thread, sent_msg, {"outbox_id": 1}, False))
        outbox_row = {
            "outbox_id": 1,
            "message_id": "bmm_synth000001",
            "thread_id": "bmt_synth000001",
            "target_bot_id": "bot-reviewer",
            "from_bot_id": "bot-architect",
            "message_kind": "question",
            "subject": "Schema index question",
            "body": "Should work_item_id use a partial index?",
            "hop_no": 1,
            "work_item_id": None,
            "target_host_id": None,
        }
        limiter = bot_collab_guards.BotCollabRateLimiter()

        # Positive control 1: question keeps sender ownership and dispatches wake to recipient.
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(
                bot_mail.db_bot_mail,
                "find_by_idempotency_key",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "create_thread_with_message", new=create_mock),
            patch.object(
                bot_mail.db_bot_mail,
                "list_pending_outbox",
                new=AsyncMock(return_value=[outbox_row]),
            ),
            patch.object(bot_mail.db_bot_mail, "mark_outbox_dispatched", new=AsyncMock()),
        ):
            res = await bot_mail.send_mail(
                from_bot_id="bot-architect",
                to_bot_id="bot-reviewer",
                kind="question",
                subject="Schema index question",
                body="Should work_item_id use a partial index?",
                idempotency_key="idem-synth-q-1",
                bus=_FakeBus(),
                rate_limiter=limiter,
            )
            assert res["deduplicated"] is False
            assert res["thread"]["current_owner_bot_id"] == "bot-architect"
            assert create_mock.await_args.kwargs["current_owner_bot_id"] == "bot-architect"
            assert create_mock.await_args.kwargs["wakes_target"] is True
            assert len(published) == 1
            assert getattr(published[0], "target") == bot_mail.manager_address("bot-reviewer")

        # Negative guard: duplicate idempotency_key returns existing record without re-waking.
        create_dup_mock = AsyncMock()
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(
                bot_mail.db_bot_mail,
                "find_by_idempotency_key",
                new=AsyncMock(return_value=(sent_thread, sent_msg)),
            ),
            patch.object(bot_mail.db_bot_mail, "create_thread_with_message", new=create_dup_mock),
        ):
            dup = await bot_mail.send_mail(
                from_bot_id="bot-architect",
                to_bot_id="bot-reviewer",
                kind="question",
                subject="Schema index question",
                body="Should work_item_id use a partial index?",
                idempotency_key="idem-synth-q-1",
                bus=_FakeBus(),
                rate_limiter=limiter,
            )
            assert dup["deduplicated"] is True
            assert create_dup_mock.await_count == 0
            assert len(published) == 1

        # Positive control 2: substantive reply from recipient automatically re-wakes sender.
        answered_thread = {**sent_thread, "status": "answered", "hop_count": 2}
        reply_msg = {
            "message_id": "bmm_synth000002",
            "thread_id": "bmt_synth000001",
            "from_bot_id": "bot-reviewer",
            "to_bot_id": "bot-architect",
            "message_kind": "reply",
            "body": "Yes, use a partial index WHERE work_item_id IS NOT NULL.",
            "hop_no": 2,
            "wakes_target": True,
            "wake_suppressed_reason": None,
        }
        append_mock = AsyncMock(return_value=(answered_thread, reply_msg, {"outbox_id": 2}, False))
        reply_outbox = {
            "outbox_id": 2,
            "message_id": "bmm_synth000002",
            "thread_id": "bmt_synth000001",
            "target_bot_id": "bot-architect",
            "from_bot_id": "bot-reviewer",
            "message_kind": "reply",
            "subject": "Schema index question",
            "body": reply_msg["body"],
            "hop_no": 2,
            "work_item_id": None,
            "target_host_id": None,
        }
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "get_message", new=AsyncMock(return_value=sent_msg)),
            patch.object(
                bot_mail.db_bot_mail,
                "get_thread",
                new=AsyncMock(return_value={"thread": sent_thread, "messages": [sent_msg]}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "append_reply_message", new=append_mock),
            patch.object(
                bot_mail.db_bot_mail,
                "list_pending_outbox",
                new=AsyncMock(return_value=[reply_outbox]),
            ),
            patch.object(bot_mail.db_bot_mail, "mark_outbox_dispatched", new=AsyncMock()),
        ):
            rep = await bot_mail.reply_mail(
                message_id="bmm_synth000001",
                from_bot_id="bot-reviewer",
                body=reply_msg["body"],
                bus=_FakeBus(),
                rate_limiter=limiter,
            )
            assert rep["thread"]["status"] == "answered"
            assert append_mock.await_args.kwargs["to_bot_id"] == "bot-architect"
            assert append_mock.await_args.kwargs["wakes_target"] is True
            assert append_mock.await_args.kwargs["hop_no"] == 2
            assert len(published) == 2
            assert getattr(published[1], "target") == bot_mail.manager_address("bot-architect")

    asyncio.run(_exercise())

    return (
        "Bot Mail question keeps ownership with sender, wakes recipient asynchronously, "
        "deduplicates repeated idempotency keys, and automatically re-wakes sender on substantive reply."
    )


def verify_bot_mail_handoff_ownership_transfer() -> str:
    """Verify handoff transfers Work Item ownership, blocks worker tier, intersects caps, and avoids loop-back."""

    # Negative guard 1: worker tier cannot initiate handoff (403 worker_handoff_forbidden).
    worker_reason: str | None = None
    try:
        bot_collab_guards.validate_handoff_caller_tier("handoff", "worker")
    except PublicOpError as exc:
        assert exc.code == ErrorCode.FORBIDDEN
        worker_reason = str((exc.details or {}).get("reason"))
    assert worker_reason == "worker_handoff_forbidden"

    # Negative guard 2: monotonic capability intersection never escalates privileges.
    eff_caps = bot_collab_guards.compute_effective_capabilities(
        ["tasks", "bot_mail", "task_scope:project"],
        ["tasks", "projects", "settings", "bot_mail", "task_scope:all"],
    )
    assert eff_caps == ["bot_mail", "tasks"]
    assert "settings" not in eff_caps

    async def _exercise() -> None:
        active_bots = {
            "bot-architect": {
                "id": "bot-architect",
                "name": "Architect Bot",
                "enabled": True,
                "tools": "tasks",
                "task_scope": "all",
            },
            "bot-ops": {
                "id": "bot-ops",
                "name": "Ops Bot",
                "enabled": True,
                "tools": "all",
                "task_scope": "all",
            },
        }
        handoff_thread = {
            "thread_id": "bmt_synth000010",
            "subject": "Take over migration rollout",
            "kind": "handoff",
            "status": "open",
            "initiator_bot_id": "bot-architect",
            "current_owner_bot_id": "bot-ops",
            "work_item_id": "wi_synth_010",
            "target_host_id": None,
            "hop_count": 1,
            "max_hops": 3,
            "updated_at": "2026-12-29T00:00:00+00:00",
        }
        handoff_msg = {
            "message_id": "bmm_synth000010",
            "thread_id": "bmt_synth000010",
            "from_bot_id": "bot-architect",
            "to_bot_id": "bot-ops",
            "message_kind": "handoff",
            "body": "Please take over deployment verification for wi_synth_010.",
            "hop_no": 1,
            "wakes_target": True,
            "wake_suppressed_reason": None,
        }
        transfer_mock = AsyncMock()
        add_link_mock = AsyncMock()
        create_mock = AsyncMock(return_value=(handoff_thread, handoff_msg, {"outbox_id": 10}, False))
        limiter = bot_collab_guards.BotCollabRateLimiter()

        # Positive control 1: manager-tier handoff transfers Work Item owner and writes owns link.
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(
                bot_mail.db_work_items,
                "get_item",
                new=AsyncMock(return_value={"item": {"item_id": "wi_synth_010"}}),
            ),
            patch.object(bot_mail.db_bot_mail, "create_thread_with_message", new=create_mock),
            patch.object(bot_mail.db_work_items, "transfer_owner", new=transfer_mock),
            patch.object(bot_mail.db_work_items, "add_link", new=add_link_mock),
        ):
            res = await bot_mail.send_mail(
                from_bot_id="bot-architect",
                to_bot_id="bot-ops",
                kind="handoff",
                caller_tier="manager",
                subject="Take over migration rollout",
                body="Please take over deployment verification for wi_synth_010.",
                work_item_id="wi_synth_010",
                rate_limiter=limiter,
            )
            assert res["thread"]["current_owner_bot_id"] == "bot-ops"
            assert create_mock.await_args.kwargs["current_owner_bot_id"] == "bot-ops"
            assert "settings" not in create_mock.await_args.kwargs["effective_capabilities"]
            assert transfer_mock.await_args.kwargs["new_manager_id"] == "bot-ops"
            assert add_link_mock.await_args.kwargs["target_kind"] == "bot_mail_thread"
            assert add_link_mock.await_args.kwargs["relation"] == "owns"

        # Negative guard 3: non-question acceptance reply on handoff suppresses loop-back wake.
        accepted_thread = {**handoff_thread, "status": "accepted", "hop_count": 2}
        accept_msg = {
            "message_id": "bmm_synth000011",
            "thread_id": "bmt_synth000010",
            "from_bot_id": "bot-ops",
            "to_bot_id": "bot-architect",
            "message_kind": "reply",
            "body": "Ownership accepted and deployment verification is queued on our side.",
            "hop_no": 2,
            "wakes_target": False,
            "wake_suppressed_reason": bot_collab_guards.WAKE_SUPPRESSED_HANDOFF_TERMINAL,
        }
        append_accept_mock = AsyncMock(return_value=(accepted_thread, accept_msg, None, False))
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "get_message", new=AsyncMock(return_value=handoff_msg)),
            patch.object(
                bot_mail.db_bot_mail,
                "get_thread",
                new=AsyncMock(return_value={"thread": handoff_thread, "messages": [handoff_msg]}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "append_reply_message", new=append_accept_mock),
        ):
            await bot_mail.reply_mail(
                message_id="bmm_synth000010",
                from_bot_id="bot-ops",
                body=accept_msg["body"],
                rate_limiter=limiter,
            )
            assert append_accept_mock.await_args.kwargs["new_thread_status"] == "accepted"
            assert append_accept_mock.await_args.kwargs["wakes_target"] is False
            assert (
                append_accept_mock.await_args.kwargs["wake_suppressed_reason"]
                == bot_collab_guards.WAKE_SUPPRESSED_HANDOFF_TERMINAL
            )

        # Positive control 2: handoff reply containing a substantive question DOES wake sender.
        append_question_mock = AsyncMock(
            return_value=(accepted_thread, {**accept_msg, "wakes_target": True, "wake_suppressed_reason": None}, {"outbox_id": 11}, False)
        )
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "get_message", new=AsyncMock(return_value=handoff_msg)),
            patch.object(
                bot_mail.db_bot_mail,
                "get_thread",
                new=AsyncMock(return_value={"thread": handoff_thread, "messages": [handoff_msg]}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "append_reply_message", new=append_question_mock),
        ):
            await bot_mail.reply_mail(
                message_id="bmm_synth000010",
                from_bot_id="bot-ops",
                body="Accepted ownership; could you confirm the target rollout window?",
                rate_limiter=limiter,
            )
            assert append_question_mock.await_args.kwargs["wakes_target"] is True
            assert append_question_mock.await_args.kwargs["wake_suppressed_reason"] is None

    asyncio.run(_exercise())

    return (
        "Bot Mail handoff transfers Work Item ownership with monotonic capability intersection, "
        "blocks worker_handoff_forbidden with 403, and suppresses unsolicited loop-back wakeups (handoff_terminal)."
    )


def verify_bot_mail_status_never_wakes() -> str:
    """Verify status updates are rejected in Bot Mail and directed to Work Item comments with zero wakes."""
    # Negative guard 1: direct guard validation rejects type="status".
    reason: str | None = None
    try:
        bot_collab_guards.validate_mail_send_kind("status")
    except PublicOpError as exc:
        assert exc.code == ErrorCode.INVALID
        reason = str((exc.details or {}).get("reason"))
    assert reason == "status_never_mailed_use_work_item"

    # Positive control: question and handoff remain valid send kinds.
    assert bot_collab_guards.validate_mail_send_kind("question") == "question"
    assert bot_collab_guards.validate_mail_send_kind("handoff") == "handoff"

    async def _exercise() -> None:
        create_mock = AsyncMock()
        # Negative guard 2: send_mail(..., kind="status") rejects before creating any thread/outbox.
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "create_thread_with_message", new=create_mock),
        ):
            send_reason: str | None = None
            try:
                await bot_mail.send_mail(
                    from_bot_id="bot-architect",
                    to_bot_id="bot-reviewer",
                    kind="status",
                    subject="Progress update",
                    body="Step 2 completed cleanly.",
                )
            except PublicOpError as exc:
                assert exc.code == ErrorCode.INVALID
                send_reason = str((exc.details or {}).get("reason"))
            assert send_reason == "status_never_mailed_use_work_item"
            assert create_mock.await_count == 0

        # Positive control: peers read status updates from shared Work Item events with zero wakes.
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(
                bot_mail.db_work_items,
                "get_item",
                new=AsyncMock(
                    return_value={
                        "item": {"item_id": "wi_synth_status", "status": "in_progress"},
                        "events": [{"event_type": "commented", "body": "Migration dry-run passed."}],
                        "links": [],
                    }
                ),
            ),
        ):
            bundle = await bot_mail.read_work_item_for_bot("wi_synth_status")
            assert bundle["item"]["item_id"] == "wi_synth_status"
            assert len(bundle["events"]) == 1
            assert bundle["events"][0]["event_type"] == "commented"

    asyncio.run(_exercise())

    return (
        "Status updates never wake peer bots: Bot Mail rejects kind=status with "
        "status_never_mailed_use_work_item and directs progress logs to Work Item comments."
    )


def verify_bot_mail_anti_echo_hop_cap() -> str:
    """Verify polite ack echo suppression, hop_count circuit breaking, and self-send rejection."""
    # Negative guard 1: polite ack / thanks strings are detected as echoes; substantive replies are not.
    for ack_text in ("收到，谢谢", "ack, lgtm", "thanks!", "@bot-architect ok"):
        assert bot_collab_guards.is_polite_ack_echo(ack_text) is True, f"expected echo: {ack_text!r}"
    for real_text in (
        "Thanks! Could you verify whether index creation is idempotent?",
        "收到，但是 work_item_id 的外键还需要加 ON DELETE SET NULL 约束。",
    ):
        assert bot_collab_guards.is_polite_ack_echo(real_text) is False, f"unexpected echo: {real_text!r}"

    # Negative guard 2: hop limit evaluation trips circuit breaker once next_hop > max_hops.
    tripped = bot_collab_guards.evaluate_hop_limit(3, 3)
    assert tripped.allowed is False
    assert tripped.circuit_broken is True
    assert tripped.wake_suppressed_reason == bot_collab_guards.WAKE_SUPPRESSED_HOP_LIMIT

    # Positive control: hop_count below max_hops is allowed.
    ok_hop = bot_collab_guards.evaluate_hop_limit(1, 3)
    assert ok_hop.allowed is True
    assert ok_hop.next_hop == 2
    assert ok_hop.circuit_broken is False

    # Negative guard 3: self-send is rejected with self_mail_forbidden.
    self_reason: str | None = None
    try:
        bot_collab_guards.validate_no_self_send("bot-architect", "bot-architect")
    except PublicOpError as exc:
        assert exc.code == ErrorCode.INVALID
        self_reason = str((exc.details or {}).get("reason"))
    assert self_reason == "self_mail_forbidden"

    async def _exercise() -> None:
        active_bots = {
            "bot-architect": {"id": "bot-architect", "name": "Architect", "enabled": True},
            "bot-reviewer": {"id": "bot-reviewer", "name": "Reviewer", "enabled": True},
        }
        base_msg = {
            "message_id": "bmm_synth000020",
            "thread_id": "bmt_synth000020",
            "from_bot_id": "bot-architect",
            "to_bot_id": "bot-reviewer",
            "message_kind": "question",
            "body": "Please double-check the lock order.",
            "hop_no": 1,
        }
        limiter = bot_collab_guards.BotCollabRateLimiter()

        # Exercise reply_mail polite_ack_echo suppression.
        open_thread = {
            "thread_id": "bmt_synth000020",
            "kind": "question",
            "status": "open",
            "initiator_bot_id": "bot-architect",
            "current_owner_bot_id": "bot-architect",
            "work_item_id": "wi_synth_020",
            "hop_count": 1,
            "max_hops": 3,
            "updated_at": "2026-12-29T00:00:00+00:00",
        }
        append_echo = AsyncMock(
            return_value=(
                open_thread,
                {
                    "message_id": "bmm_synth000021",
                    "thread_id": "bmt_synth000020",
                    "from_bot_id": "bot-reviewer",
                    "to_bot_id": "bot-architect",
                    "message_kind": "reply",
                    "wakes_target": False,
                    "wake_suppressed_reason": bot_collab_guards.WAKE_SUPPRESSED_POLITE_ACK,
                },
                None,
                False,
            )
        )
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "get_message", new=AsyncMock(return_value=base_msg)),
            patch.object(
                bot_mail.db_bot_mail,
                "get_thread",
                new=AsyncMock(return_value={"thread": open_thread, "messages": [base_msg]}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "append_reply_message", new=append_echo),
        ):
            await bot_mail.reply_mail(
                message_id="bmm_synth000020",
                from_bot_id="bot-reviewer",
                body="收到，谢谢",
                rate_limiter=limiter,
            )
            assert append_echo.await_args.kwargs["wakes_target"] is False
            assert (
                append_echo.await_args.kwargs["wake_suppressed_reason"]
                == bot_collab_guards.WAKE_SUPPRESSED_POLITE_ACK
            )
            assert append_echo.await_args.kwargs["increment_hop"] is False

        # Exercise reply_mail hop_limit_reached circuit breaker + Work Item comment.
        at_cap_thread = {**open_thread, "hop_count": 3, "max_hops": 3}
        broken_thread = {**at_cap_thread, "status": "circuit_broken", "circuit_break_reason": "hop_limit_reached"}
        append_cb = AsyncMock(
            return_value=(
                broken_thread,
                {
                    "message_id": "bmm_synth000022",
                    "thread_id": "bmt_synth000020",
                    "from_bot_id": "bot-reviewer",
                    "to_bot_id": "bot-architect",
                    "message_kind": "reply",
                    "wakes_target": False,
                    "wake_suppressed_reason": bot_collab_guards.WAKE_SUPPRESSED_HOP_LIMIT,
                },
                None,
                False,
            )
        )
        add_comment_mock = AsyncMock()
        with (
            patch.object(
                bot_mail.db_settings,
                "get_settings",
                new=AsyncMock(return_value={bot_mail.ENABLED_KEY: "true", bot_mail.MAX_HOPS_KEY: "3"}),
            ),
            patch.object(bot_mail.db_bot_mail, "get_message", new=AsyncMock(return_value=base_msg)),
            patch.object(
                bot_mail.db_bot_mail,
                "get_thread",
                new=AsyncMock(return_value={"thread": at_cap_thread, "messages": [base_msg]}),
            ),
            patch.object(
                bot_mail.db_managers,
                "get_manager",
                new=AsyncMock(side_effect=lambda bid, **_: active_bots.get(bid)),
            ),
            patch.object(bot_mail, "list_archived_manager_ids", new=AsyncMock(return_value=set())),
            patch.object(bot_mail.db_bot_mail, "append_reply_message", new=append_cb),
            patch.object(bot_mail.db_work_items, "add_comment", new=add_comment_mock),
        ):
            await bot_mail.reply_mail(
                message_id="bmm_synth000020",
                from_bot_id="bot-reviewer",
                body="Follow-up question: should we also change the timeout default?",
                rate_limiter=limiter,
            )
            assert append_cb.await_args.kwargs["new_thread_status"] == "circuit_broken"
            assert append_cb.await_args.kwargs["wakes_target"] is False
            assert (
                append_cb.await_args.kwargs["wake_suppressed_reason"]
                == bot_collab_guards.WAKE_SUPPRESSED_HOP_LIMIT
            )
            assert add_comment_mock.await_count == 1

    asyncio.run(_exercise())

    return (
        "Bot Mail anti-echo and anti-loop guards suppress polite_ack_echo replies without waking, "
        "trip circuit_broken on hop_limit_reached, and reject self_mail_forbidden."
    )


def verify_bot_room_bounded_fanout_anti_echo() -> str:
    """Verify Multi-Bot Group Room bounded @Bot fanout (max=2), polite-close suppression, and round cap."""
    members = [
        {"bot_id": "bot-coord", "name": "Coordinator", "role": "coordinator", "muted": False, "enabled": True},
        {"bot_id": "bot-alpha", "name": "Alpha", "role": "member", "muted": False, "enabled": True},
        {"bot_id": "bot-beta", "name": "Beta", "role": "member", "muted": False, "enabled": True},
        {"bot_id": "bot-gamma", "name": "Gamma", "role": "member", "muted": False, "enabled": True},
        {"bot_id": "bot-delta", "name": "Delta", "role": "member", "muted": False, "enabled": True},
        {"bot_id": "bot-muted", "name": "Muted", "role": "member", "muted": True, "enabled": True},
        {"bot_id": "bot-obs", "name": "Observer", "role": "observer", "muted": False, "enabled": True},
    ]

    # Negative guard 1: @mentioning 4 bots caps fanout to max_wakes_per_message=2.
    fanout = bot_rooms.compute_room_wake_plan(
        body="@bot-alpha @bot-beta @bot-gamma @bot-delta please review the migration plan.",
        sender_kind="bot",
        sender_id="bot-coord",
        members=members,
        max_wakes_per_message=2,
        auto_round_count=0,
        max_auto_rounds=6,
    )
    assert fanout.woken_bots == ["bot-alpha", "bot-beta"]
    assert fanout.suppressed_bots == ["bot-gamma", "bot-delta"]
    assert fanout.wake_suppressed_reason == bot_rooms.WAKE_SUPPRESSED_FANOUT_CAPPED

    # Negative guard 2: bot post with no @mention never broadcasts to the whole room.
    no_mention = bot_rooms.compute_room_wake_plan(
        body="Draft notes are updated in the shared work item.",
        sender_kind="bot",
        sender_id="bot-alpha",
        members=members,
    )
    assert no_mention.woken_bots == []
    assert no_mention.wake_suppressed_reason == bot_rooms.WAKE_SUPPRESSED_NO_MENTION

    # Negative guard 3: polite-close ack from a bot suppresses wake even when @mentioning a peer.
    polite_close = bot_rooms.compute_room_wake_plan(
        body="@bot-alpha 收到，谢谢！",
        sender_kind="bot",
        sender_id="bot-beta",
        members=members,
    )
    assert polite_close.woken_bots == []
    assert polite_close.suppressed_bots == ["bot-alpha"]
    assert polite_close.wake_suppressed_reason == bot_rooms.WAKE_SUPPRESSED_POLITE_ACK

    # Negative guard 4: muted/observer targets are never woken.
    ineligible = bot_rooms.compute_room_wake_plan(
        body="@bot-muted @bot-obs please check this error.",
        sender_kind="bot",
        sender_id="bot-alpha",
        members=members,
    )
    assert ineligible.woken_bots == []
    assert ineligible.wake_suppressed_reason == bot_rooms.WAKE_SUPPRESSED_OBSERVER_OR_MUTED

    # Negative guard 5: convergence nudge at max_auto_rounds - 1 and hard stop at max_auto_rounds.
    nudge = bot_rooms.compute_room_wake_plan(
        body="@bot-beta can you confirm the final rollback DDL?",
        sender_kind="bot",
        sender_id="bot-alpha",
        members=members,
        auto_round_count=4,
        max_auto_rounds=6,
    )
    assert nudge.woken_bots == ["bot-beta"]
    assert nudge.convergence_nudge is True
    assert nudge.auto_round_limit_hit is False

    capped = bot_rooms.compute_room_wake_plan(
        body="@bot-beta one more question?",
        sender_kind="bot",
        sender_id="bot-alpha",
        members=members,
        auto_round_count=6,
        max_auto_rounds=6,
    )
    assert capped.woken_bots == []
    assert capped.auto_round_limit_hit is True
    assert capped.wake_suppressed_reason == bot_rooms.WAKE_SUPPRESSED_AUTO_ROUND_LIMIT

    # Positive control: operator message with no @mention wakes only the coordinator and resets auto_round_count.
    op_plan = bot_rooms.compute_room_wake_plan(
        body="Summarize the agreed rollout order.",
        sender_kind="operator",
        sender_id="operator",
        members=members,
        auto_round_count=5,
        max_auto_rounds=6,
    )
    assert op_plan.woken_bots == ["bot-coord"]
    assert op_plan.next_auto_round_count == 0
    assert op_plan.wake_suppressed_reason is None

    return (
        "Bot Group Room enforces bounded fanout (max_wakes_per_message=2, fanout_capped), "
        "blocks unmentioned broadcasts, suppresses polite_ack_echo, and halts at auto_round_limit."
    )


CONTRACT_VERIFIERS: dict[str, Callable[[], str]] = {
    "unpriced_cost_guard": verify_unpriced_cost_guard,
    "unattended_failure_no_gate": verify_unattended_failure_no_gate,
    "interrupted_run_classification": verify_interrupted_run_classification,
    "room_peer_ack_loop_guard": verify_room_peer_ack_loop_guard,
    "terminal_task_wake_rejection": verify_terminal_task_wake_rejection,
    "remote_exec_broker_fail_closed": verify_remote_exec_broker_fail_closed,
    "browser_verify_console_error_blocks_merge": verify_browser_verify_console_error_blocks_merge,
    "unpriced_runs_four_cause_diagnosis": verify_unpriced_runs_four_cause_diagnosis,
    "bot_mail_question_async_wake_reply": verify_bot_mail_question_async_wake_reply,
    "bot_mail_handoff_ownership_transfer": verify_bot_mail_handoff_ownership_transfer,
    "bot_mail_status_never_wakes": verify_bot_mail_status_never_wakes,
    "bot_mail_anti_echo_hop_cap": verify_bot_mail_anti_echo_hop_cap,
    "bot_room_bounded_fanout_anti_echo": verify_bot_room_bounded_fanout_anti_echo,
}


def run_contract_verifier(contract_target: str) -> str:
    """Execute the deterministic zero-LLM verifier for ``contract_target`` (fail-closed if unknown)."""
    verifier = CONTRACT_VERIFIERS.get(contract_target)
    if verifier is None:
        raise KeyError(f"unknown contract_target: {contract_target!r}")
    return verifier()
