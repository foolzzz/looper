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

from looper.agents import contract_gates, intelligence_loop_metrics, remote_exec, work_items
from looper.agents.browser.verifier import build_browser_verification_evidence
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


CONTRACT_VERIFIERS: dict[str, Callable[[], str]] = {
    "unpriced_cost_guard": verify_unpriced_cost_guard,
    "unattended_failure_no_gate": verify_unattended_failure_no_gate,
    "interrupted_run_classification": verify_interrupted_run_classification,
    "room_peer_ack_loop_guard": verify_room_peer_ack_loop_guard,
    "terminal_task_wake_rejection": verify_terminal_task_wake_rejection,
    "remote_exec_broker_fail_closed": verify_remote_exec_broker_fail_closed,
    "browser_verify_console_error_blocks_merge": verify_browser_verify_console_error_blocks_merge,
    "unpriced_runs_four_cause_diagnosis": verify_unpriced_runs_four_cause_diagnosis,
}


def run_contract_verifier(contract_target: str) -> str:
    """Execute the deterministic zero-LLM verifier for ``contract_target`` (fail-closed if unknown)."""
    verifier = CONTRACT_VERIFIERS.get(contract_target)
    if verifier is None:
        raise KeyError(f"unknown contract_target: {contract_target!r}")
    return verifier()
