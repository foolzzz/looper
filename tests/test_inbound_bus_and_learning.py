"""Unit & contract tests for DE-3: Unified InboundEvent Bus, GitHub Connector & Diff-Gated Flywheel.

Covers:
- Migration 2720 discovery, order, DDL constraints, and idempotent pending/apply hooks;
- Global Routing Phase 3 InboundEvent Bus: 5 unified source kinds, dedupe_key idempotency,
  anti-self-loop guard, monotonic capability ceiling intersection, EntityWatch bot allowlist
  filtering and human-takeover auto-pause;
- Native GitHub Issues/PR bidirectional connector: constant-time HMAC-SHA256 verification,
  6 typed event parsers, deterministic PR fingerprints with EntityWatch drift detection,
  and human commit/review takeover auto-pause;
- Diff-gated self-learning flywheel: unified diff + SHA-256 helpers, Playbook drift 409
  conflict check + atomic version bump, and knowledge-note vault-gate preservation;
- All 6 ``/api/v1/inbound_bus/*`` & ``/api/v1/learning_proposals/*`` operations and
  read-only mobile scope guards.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    api_v1,
    entity_watch,
    github_connector,
    inbound_bus,
    learning_flywheel,
    mobile_auth,
)
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import inbound_and_learning as de3_domain
from looper.db import digital_employee_autonomy as db_autonomy
from looper.db import inbound_bus_and_learning as db_inbound
from looper.db import migrations
from looper.db.migrations import inbound_bus_and_learning as de3_migration


# --- Migration 2720 ---


def test_migration_2720_discovered_and_declares_two_tables():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "inbound_bus_and_learning" in by_name
    mig = by_name["inbound_bus_and_learning"]
    assert mig.order == 2720
    assert mig.pending_order == 2720

    for table in ("inbound_event_log", "learning_proposals"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in mig.fresh_ddl
        assert f"DROP TABLE IF EXISTS {table}" in mig.rollback_ddl
    assert "dedupe_key" in mig.fresh_ddl and "UNIQUE NOT NULL" in mig.fresh_ddl
    for src in ("'channel'", "'webhook'", "'github'", "'schedule'", "'message_stream'"):
        assert src in mig.fresh_ddl
    for dec in (
        "'dispatched'",
        "'deduped'",
        "'self_loop_ignored'",
        "'bot_filtered'",
        "'human_takeover_paused'",
        "'unmatched'",
    ):
        assert dec in mig.fresh_ddl
    for kind in ("'playbook'", "'knowledge_note'", "'routing_rule'"):
        assert kind in mig.fresh_ddl
    for status in ("'pending'", "'approved'", "'rejected'", "'applied'"):
        assert status in mig.fresh_ddl


def test_migration_2720_pending_and_apply_are_idempotent():
    class _FakeConn:
        def __init__(self) -> None:
            self.applied = False
            self.existing_tables: set[str] = set()

        async def fetchval(self, query: str, *args):
            if "schema_migrations" in query:
                return self.applied
            if "to_regclass" in query:
                return args[0] in self.existing_tables
            raise AssertionError(f"unexpected query: {query}")

        async def execute(self, sql: str, *args):
            if "INSERT INTO schema_migrations" in sql:
                self.applied = True
            for tbl in de3_migration._TABLES:
                if f"CREATE TABLE IF NOT EXISTS {tbl}" in sql:
                    self.existing_tables.add(tbl)

    async def check():
        conn = _FakeConn()
        assert await de3_migration.pending(conn) is True
        assert await de3_migration.apply(conn, sql="", state="") is True
        assert conn.applied is True
        assert conn.existing_tables == {"inbound_event_log", "learning_proposals"}
        # Second run is a clean no-op.
        assert await de3_migration.pending(conn) is False
        assert await de3_migration.apply(conn, sql="", state="") is False

    asyncio.run(check())


# --- Global Routing Phase 3: Monotonic Ceiling & Anti-Self-Loop ---


def test_intersect_capability_ceiling_is_strictly_monotonic():
    mgr = ["chat", "shell", "files.read", "tasks.create", "vault.write"]
    untrusted_webhook = ["chat", "files.read", "vault.read", "github.merge"]
    effective = inbound_bus.intersect_capability_ceiling(mgr, untrusted_webhook)
    assert effective == frozenset({"chat", "files.read"})
    # Never escalates beyond manager or source ceiling.
    assert effective <= set(mgr)
    assert effective <= set(untrusted_webhook)
    assert "shell" not in effective
    assert "vault.write" not in effective
    assert "github.merge" not in effective

    # Fail-closed on empty ceiling or manager caps.
    assert inbound_bus.intersect_capability_ceiling(mgr, []) == frozenset()
    assert inbound_bus.intersect_capability_ceiling([], untrusted_webhook) == frozenset()

    # Wildcards cannot escalate past explicit bounds or produce unbounded sets.
    assert inbound_bus.intersect_capability_ceiling(["*"], ["chat", "files.read"]) == frozenset({"chat", "files.read"})
    assert inbound_bus.intersect_capability_ceiling(["chat"], ["*"]) == frozenset({"chat"})
    assert inbound_bus.intersect_capability_ceiling(["*"], ["*"]) == frozenset()


def test_is_self_bot_author_matches_default_and_custom_identities():
    assert inbound_bus.is_self_bot_author("looper") is True
    assert inbound_bus.is_self_bot_author("@Looper[bot]") is True
    assert inbound_bus.is_self_bot_author("looper-bot") is True
    assert inbound_bus.is_self_bot_author("alice") is False
    assert inbound_bus.is_self_bot_author("custom-helper[bot]", bot_identities=["custom-helper[bot]"]) is True
    assert inbound_bus.is_self_bot_author("looper", bot_identities=["custom-helper[bot]"]) is False


def test_inbound_event_supports_all_five_source_kinds():
    for kind in ("channel", "webhook", "github", "schedule", "message_stream"):
        ev = inbound_bus.InboundEvent.from_mapping({
            "source_kind": kind,
            "dedupe_key": f"{kind}:evt-1",
            "routed_manager_id": "manager-ops",
        })
        assert ev.source_kind.value == kind
        caps = inbound_bus.effective_capabilities_for_event(ev, ["chat", "shell", "tasks.read"])
        assert "shell" not in caps
        assert "chat" in caps

    with pytest.raises(inbound_bus.InboundBusError):
        inbound_bus.InboundEvent.from_mapping({"source_kind": "unknown", "dedupe_key": "x"})
    with pytest.raises(inbound_bus.InboundBusError):
        inbound_bus.InboundEvent.from_mapping({"source_kind": "channel", "dedupe_key": "   "})


def test_inbound_bus_dedupe_self_loop_bot_filter_and_human_takeover(monkeypatch):
    stored_events: dict[str, dict] = {}
    watches_state: dict[str, dict] = {
        "ew-pr-42": {
            "watch_id": "ew-pr-42",
            "manager_id": "manager-pr",
            "entity_kind": "pull_request",
            "entity_ref": "github:org/repo#42",
            "state": "watching",
            "last_fingerprint": github_connector.compute_pr_fingerprint("aaa111", "pr"),
            "attempt_count": 0,
            "max_attempts": 3,
            "human_takeover": False,
            "bot_allowlist": ["ci-checker[bot]"],
            "metadata": {},
            "updated_at": "2026-12-15T00:00:00Z",
            "created_at": "2026-12-15T00:00:00Z",
        }
    }

    async def fake_get_by_dedupe(dedupe_key, *, pool=None):
        return stored_events.get(dedupe_key)

    async def fake_record_event(**kwargs):
        dk = kwargs["dedupe_key"]
        if dk in stored_events:
            return stored_events[dk], False
        row = {
            "event_id": kwargs.get("event_id") or f"iev-{len(stored_events) + 1}",
            "dedupe_key": dk,
            "source_kind": kwargs["source_kind"],
            "source_ref": kwargs.get("source_ref", ""),
            "subject_key": kwargs.get("subject_key", ""),
            "author_id": kwargs.get("author_id", ""),
            "is_self_bot": bool(kwargs.get("is_self_bot", False)),
            "routed_manager_id": kwargs.get("routed_manager_id"),
            "watch_id": kwargs.get("watch_id"),
            "decision": kwargs["decision"],
            "payload_summary": dict(kwargs.get("payload_summary") or {}),
            "created_at": "2026-12-15T00:00:00Z",
        }
        stored_events[dk] = row
        return row, True

    async def fake_list_watches(manager_id=None, *, state=None, entity_kind=None, pool=None):
        return [
            w for w in watches_state.values()
            if manager_id is None or w["manager_id"] == manager_id
        ]

    async def fake_update_watch(watch_id, **kwargs):
        w = dict(watches_state[watch_id])
        w["state"] = kwargs["state"]
        if kwargs.get("last_fingerprint") is not None:
            w["last_fingerprint"] = kwargs["last_fingerprint"]
        if kwargs.get("human_takeover") is not None:
            w["human_takeover"] = kwargs["human_takeover"]
        if kwargs.get("metadata") is not None:
            w["metadata"] = dict(kwargs["metadata"])
        watches_state[watch_id] = w
        return w

    monkeypatch.setattr(db_inbound, "get_inbound_event_by_dedupe_key", fake_get_by_dedupe)
    monkeypatch.setattr(db_inbound, "record_inbound_event", fake_record_event)
    monkeypatch.setattr(db_autonomy, "list_watches", fake_list_watches)
    monkeypatch.setattr(db_autonomy, "update_watch", fake_update_watch)
    monkeypatch.setattr(db_autonomy, "get_owned_trigger_by_ref", AsyncMock(return_value=None))

    async def check():
        # 1. Anti-self-loop guard drops Looper's own bot events.
        res_self = await inbound_bus.process_inbound_event({
            "source_kind": "github",
            "dedupe_key": "gh:self-1",
            "subject_key": "github:org/repo#42",
            "author_id": "looper[bot]",
            "is_bot": True,
        })
        assert res_self.decision is inbound_bus.EventDecision.SELF_LOOP_IGNORED
        assert res_self.event_record["is_self_bot"] is True
        assert watches_state["ew-pr-42"]["state"] == "watching"

        # 2. Deduplication check returns deduped on replay.
        res_dup = await inbound_bus.process_inbound_event({
            "source_kind": "github",
            "dedupe_key": "gh:self-1",
            "subject_key": "github:org/repo#42",
            "author_id": "looper[bot]",
        })
        assert res_dup.decision is inbound_bus.EventDecision.DEDUPED
        assert res_dup.deduped is True

        # 3. Non-allowlisted bot is filtered out.
        res_noisy_bot = await inbound_bus.process_inbound_event({
            "source_kind": "github",
            "dedupe_key": "gh:noisy-bot-1",
            "subject_key": "github:org/repo#42",
            "entity_kind": "pull_request",
            "entity_ref": "github:org/repo#42",
            "author_id": "noisy-marketing[bot]",
            "is_bot": True,
        })
        assert res_noisy_bot.decision is inbound_bus.EventDecision.BOT_FILTERED
        assert res_noisy_bot.watch["watch_id"] == "ew-pr-42"

        # 4. Allowlisted bot dispatches with monotonic capability intersection.
        res_ok_bot = await inbound_bus.process_inbound_event(
            {
                "source_kind": "github",
                "dedupe_key": "gh:ci-bot-1",
                "subject_key": "github:org/repo#42",
                "entity_kind": "pull_request",
                "entity_ref": "github:org/repo#42",
                "author_id": "ci-checker[bot]",
                "is_bot": True,
            },
            manager_capabilities=["chat", "shell", "github.read", "github.comment"],
        )
        assert res_ok_bot.decision is inbound_bus.EventDecision.DISPATCHED
        assert res_ok_bot.routed_manager_id == "manager-pr"
        assert "shell" not in res_ok_bot.effective_capabilities
        assert set(res_ok_bot.effective_capabilities) == {"chat", "github.read", "github.comment"}

        # 5. Human takeover signal automatically pauses the EntityWatch!
        new_fp = github_connector.compute_pr_fingerprint("bbb222", "pr")
        res_takeover = await inbound_bus.process_inbound_event({
            "source_kind": "github",
            "dedupe_key": "gh:human-sync-1",
            "subject_key": "github:org/repo#42",
            "entity_kind": "pull_request",
            "entity_ref": "github:org/repo#42",
            "author_id": "alice",
            "is_bot": False,
            "is_human_takeover_signal": True,
            "fingerprint": new_fp,
            "title": "Human pushed commit",
        })
        assert res_takeover.decision is inbound_bus.EventDecision.HUMAN_TAKEOVER_PAUSED
        assert watches_state["ew-pr-42"]["state"] == "human_takeover_paused"
        assert watches_state["ew-pr-42"]["human_takeover"] is True
        assert watches_state["ew-pr-42"]["last_fingerprint"] == new_fp

        # 6. Subsequent events on paused watch remain paused.
        res_after = await inbound_bus.process_inbound_event({
            "source_kind": "github",
            "dedupe_key": "gh:ci-after-pause",
            "subject_key": "github:org/repo#42",
            "entity_kind": "pull_request",
            "entity_ref": "github:org/repo#42",
            "author_id": "ci-checker[bot]",
            "is_bot": True,
        })
        assert res_after.decision is inbound_bus.EventDecision.HUMAN_TAKEOVER_PAUSED

        # 7. Unmatched event without manager or watch records unmatched.
        res_unmatched = await inbound_bus.process_inbound_event({
            "source_kind": "webhook",
            "dedupe_key": "wh:orphan-1",
            "subject_key": "external:unknown#999",
            "author_id": "external-user",
        })
        assert res_unmatched.decision is inbound_bus.EventDecision.UNMATCHED

    asyncio.run(check())


# --- Native GitHub Connector ---


def test_github_hmac_signature_verification():
    secret = "test-gh-webhook-secret"
    body = b'{"action":"opened","number":42}'
    sig = github_connector.sign_github_payload(secret, body)
    assert sig.startswith("sha256=")
    assert github_connector.verify_github_signature(secret, body, sig) is True
    assert github_connector.verify_github_signature(secret, body, sig.upper()) is True
    # Tampered body, wrong secret, missing prefix, invalid hex all fail.
    assert github_connector.verify_github_signature(secret, b'{"action":"closed"}', sig) is False
    assert github_connector.verify_github_signature("wrong-secret", body, sig) is False
    assert github_connector.verify_github_signature(secret, body, sig.removeprefix("sha256=")) is False
    assert github_connector.verify_github_signature(secret, body, "sha256=not-hex") is False
    assert github_connector.verify_github_signature("", body, sig) is False
    assert github_connector.verify_github_signature(secret, body, None) is False


def test_github_pr_fingerprint_integrates_with_entity_watch_drift_gate():
    fp1 = github_connector.compute_pr_fingerprint("deadbeef1234", "pr")
    fp1_again = github_connector.compute_pr_fingerprint("DEADBEEF1234 ", "PR")
    fp2 = github_connector.compute_pr_fingerprint("cafebabe5678", "pr")
    fp_diff_scope = github_connector.compute_pr_fingerprint("deadbeef1234", "merge")
    assert fp1 == fp1_again
    assert fp1 != fp2
    assert fp1 != fp_diff_scope

    watch = entity_watch.EntityWatch(
        watch_id="ew-pr-1",
        manager_id="manager-pr",
        entity_kind="pull_request",
        entity_ref="github:org/repo#10",
        last_fingerprint=fp2,
    )
    assert entity_watch.verify_action_fingerprint(watch, fp2)["verified"] is True
    with pytest.raises(entity_watch.FingerprintDriftError) as exc_info:
        entity_watch.verify_action_fingerprint(watch, fp1)
    assert exc_info.value.code == "fingerprint_drifted"


def test_parse_github_events_all_six_types():
    repo = {"full_name": "acme/widgets"}

    # 1. pull_request (human synchronize -> human takeover signal)
    ev_pr = github_connector.parse_github_event(
        "pull_request",
        {
            "action": "synchronize",
            "repository": repo,
            "sender": {"login": "alice", "type": "User"},
            "pull_request": {
                "id": 1001,
                "number": 42,
                "title": "Fix race condition",
                "state": "open",
                "head": {"sha": "abc123def456"},
            },
        },
        delivery_id="deliv-pr-1",
    )
    assert ev_pr.source_kind is inbound_bus.SourceKind.GITHUB
    assert ev_pr.dedupe_key == "github:deliv-pr-1"
    assert ev_pr.subject_key == "github:acme/widgets#42"
    assert ev_pr.entity_kind == "pull_request"
    assert ev_pr.fingerprint == github_connector.compute_pr_fingerprint("abc123def456", "pr")
    assert ev_pr.is_human_takeover_signal is True
    assert ev_pr.is_bot is False

    # 2. pull_request_review (human submitted -> takeover; bot submitted -> not takeover)
    ev_rev_human = github_connector.parse_github_event(
        "pull_request_review",
        {
            "action": "submitted",
            "repository": repo,
            "sender": {"login": "bob", "type": "User"},
            "pull_request": {"number": 42, "title": "Fix race", "head": {"sha": "abc123def456"}},
            "review": {"id": 555, "state": "changes_requested", "commit_id": "abc123def456", "body": "Please fix"},
        },
        delivery_id="deliv-rev-1",
    )
    assert ev_rev_human.subject_key == "github:acme/widgets#42"
    assert ev_rev_human.is_human_takeover_signal is True

    ev_rev_bot = github_connector.parse_github_event(
        "pull_request_review",
        {
            "action": "submitted",
            "repository": repo,
            "sender": {"login": "linter[bot]", "type": "Bot"},
            "pull_request": {"number": 42, "title": "Fix race", "head": {"sha": "abc123def456"}},
            "review": {"id": 556, "state": "commented", "commit_id": "abc123def456", "body": "Nit"},
        },
        delivery_id="deliv-rev-2",
    )
    assert ev_rev_bot.is_bot is True
    assert ev_rev_bot.is_human_takeover_signal is False

    # 3. issue_comment (PR comment + /takeover detection)
    ev_comment = github_connector.parse_github_event(
        "issue_comment",
        {
            "action": "created",
            "repository": repo,
            "sender": {"login": "alice", "type": "User"},
            "issue": {"number": 42, "title": "Fix race", "pull_request": {"url": "https://example.test/pr/42"}},
            "comment": {"id": 888, "body": "/takeover I will handle this PR"},
        },
        delivery_id="deliv-cmt-1",
    )
    assert ev_comment.entity_kind == "pull_request"
    assert ev_comment.subject_key == "github:acme/widgets#42"
    assert ev_comment.is_human_takeover_signal is True

    # 4. check_suite (linked to PR #42)
    ev_cs = github_connector.parse_github_event(
        "check_suite",
        {
            "action": "completed",
            "repository": repo,
            "sender": {"login": "github-actions[bot]", "type": "Bot"},
            "check_suite": {
                "id": 9001,
                "status": "completed",
                "conclusion": "failure",
                "head_sha": "abc123def456",
                "pull_requests": [{"number": 42}],
            },
        },
        delivery_id="deliv-cs-1",
    )
    assert ev_cs.subject_key == "github:acme/widgets#42"
    assert ev_cs.fingerprint == github_connector.compute_pr_fingerprint("abc123def456", "pr")
    assert ev_cs.is_bot is True

    # 5. workflow_run (linked to PR #42)
    ev_wf = github_connector.parse_github_event(
        "workflow_run",
        {
            "action": "completed",
            "repository": repo,
            "sender": {"login": "github-actions[bot]", "type": "Bot"},
            "workflow_run": {
                "id": 7001,
                "name": "CI",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": "abc123def456",
                "pull_requests": [{"number": 42}],
            },
        },
    )
    assert ev_wf.subject_key == "github:acme/widgets#42"
    assert ev_wf.dedupe_key.startswith("github:auto:")

    # 6. issues
    ev_issue = github_connector.parse_github_event(
        "issues",
        {
            "action": "opened",
            "repository": repo,
            "sender": {"login": "carol", "type": "User"},
            "issue": {"id": 3001, "number": 99, "title": "Memory leak", "state": "open"},
        },
        delivery_id="deliv-iss-1",
    )
    assert ev_issue.entity_kind == "issue"
    assert ev_issue.subject_key == "github:acme/widgets#99"
    assert ev_issue.is_human_takeover_signal is False

    # Bidirectional outbound payload builders
    outbound = github_connector.build_github_comment_payload(
        "acme/widgets", 42, "Investigated CI failure.", expected_fingerprint=ev_pr.fingerprint
    )
    assert outbound["path"] == "/repos/acme/widgets/issues/42/comments"
    assert outbound["expected_fingerprint"] == ev_pr.fingerprint

    # Unsupported event type rejected
    with pytest.raises(github_connector.GitHubEventError):
        github_connector.parse_github_event("star", {"repository": repo})


# --- Diff-Gated Self-Learning Flywheel ---


def test_learning_flywheel_playbook_approval_and_drift_conflict():
    base_sop = "1. Check error rate.\n2. Check deploy history.\n"
    proposed_sop = "1. Check error rate.\n2. Check upstream timeout metrics.\n3. Check deploy history.\n"

    proposal = learning_flywheel.create_playbook_proposal(
        manager_id="manager-ops",
        playbook_slug="incident-triage",
        title="Include upstream timeout check",
        current_sop_markdown=base_sop,
        proposed_sop_markdown=proposed_sop,
        rationale="Operator corrected triage order",
    )
    assert proposal.status is learning_flywheel.ProposalStatus.PENDING
    assert proposal.base_sha256 == learning_flywheel.sha256_text(base_sop)
    assert "+2. Check upstream timeout metrics." in proposal.proposed_diff

    # Reject identical no-op proposals.
    with pytest.raises(learning_flywheel.LearningProposalError):
        learning_flywheel.create_playbook_proposal(
            manager_id="manager-ops",
            playbook_slug="incident-triage",
            title="No-op",
            current_sop_markdown=base_sop,
            proposed_sop_markdown=base_sop,
        )

    # Approving against drifted content raises 409 conflict!
    drifted_sop = base_sop + "4. Someone else edited this.\n"
    with pytest.raises(learning_flywheel.ProposalConflictError) as exc_info:
        learning_flywheel.decide_learning_proposal(
            proposal,
            decision="approve",
            current_content=drifted_sop,
        )
    assert exc_info.value.code == "conflict"
    assert exc_info.value.expected_sha256 == proposal.base_sha256
    assert exc_info.value.actual_sha256 == learning_flywheel.sha256_text(drifted_sop)

    # Approving against matching base succeeds and marks applied.
    approved = learning_flywheel.decide_learning_proposal(
        proposal,
        decision="approve",
        reviewer_note="Verified diff",
        current_content=base_sop,
    )
    assert approved.proposal.status is learning_flywheel.ProposalStatus.APPLIED
    assert approved.applied_to_target is True
    assert approved.ready_for_vault_apply is False

    # Re-deciding an already applied proposal raises conflict.
    with pytest.raises(learning_flywheel.ProposalConflictError):
        learning_flywheel.decide_learning_proposal(approved.proposal, decision="reject")


def test_learning_flywheel_knowledge_note_preserves_vault_diff_gate():
    note_prop = learning_flywheel.create_knowledge_note_proposal(
        manager_id="manager-ops",
        note_path="runbooks/timeout.md",
        title="Record timeout threshold",
        current_content="# Timeouts\nDefault: 5s\n",
        proposed_content="# Timeouts\nDefault: 3s\n",
        rationale="Updated SLA",
    )
    assert note_prop.status is learning_flywheel.ProposalStatus.PENDING
    assert "-Default: 5s" in note_prop.proposed_diff
    assert "+Default: 3s" in note_prop.proposed_diff

    # Traversal paths are rejected.
    with pytest.raises(learning_flywheel.LearningProposalError):
        learning_flywheel.create_knowledge_note_proposal(
            manager_id="manager-ops",
            note_path="../secrets.md",
            title="Bad path",
            current_content="",
            proposed_content="x",
        )

    # Approval marks approved (ready_for_vault_apply=True) and does NOT auto-apply to vault.
    decided = learning_flywheel.decide_learning_proposal(
        note_prop,
        decision="approve",
        reviewer_note="Queue for vault apply",
        current_content="# Timeouts\nDefault: 5s\n",
    )
    assert decided.proposal.status is learning_flywheel.ProposalStatus.APPROVED
    assert decided.applied_to_target is False
    assert decided.ready_for_vault_apply is True


# --- API v1 Domain & Mobile Scope Guard ---


def test_de3_v1_operations_registered_and_mobile_guarded():
    expected_ops = {
        "inbound_bus.ingest": "write",
        "inbound_bus.events_list": "read",
        "inbound_bus.github_ingest": "write",
        "learning_proposals.list": "read",
        "learning_proposals.create": "write",
        "learning_proposals.decide": "write",
    }
    by_id = {op.operation_id: op for op in api_v1.operations()}
    for op_id, expected_risk in expected_ops.items():
        assert op_id in by_id, f"missing operation {op_id}"
        op = by_id[op_id]
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE
        assert op.risk == expected_risk
        if expected_risk != "read":
            assert op_id in mobile_auth._READ_ONLY_DENIED_OPS


def test_de3_v1_domain_github_signature_and_learning_proposals_end_to_end(monkeypatch):
    playbooks_store = {
        ("manager-ops", "incident-triage"): {
            "playbook_id": "pb-1",
            "manager_id": "manager-ops",
            "slug": "incident-triage",
            "title": "Incident Triage",
            "trigger_keywords": ["5xx", "alert"],
            "sop_markdown": "1. Inspect logs.\n",
            "required_tools": ["read_logs"],
            "stakes_level": "medium",
            "enabled": True,
            "version": 1,
            "updated_at": "2026-12-15T00:00:00Z",
        }
    }
    proposals_store: dict[str, dict] = {}
    events_store: dict[str, dict] = {}

    async def fake_find_pb(manager_id, target_ref, *, pool=None):
        return playbooks_store.get((manager_id, target_ref))

    async def fake_create_prop(**kwargs):
        row = {
            "proposal_id": kwargs["proposal_id"],
            "manager_id": kwargs["manager_id"],
            "target_kind": kwargs["target_kind"],
            "target_ref": kwargs["target_ref"],
            "title": kwargs["title"],
            "rationale": kwargs.get("rationale", ""),
            "base_sha256": kwargs.get("base_sha256", ""),
            "proposed_diff": kwargs.get("proposed_diff", ""),
            "proposed_content": kwargs.get("proposed_content", ""),
            "status": kwargs.get("status", "pending"),
            "reviewer_note": kwargs.get("reviewer_note", ""),
            "created_at": "2026-12-15T00:00:00Z",
            "updated_at": "2026-12-15T00:00:00Z",
        }
        proposals_store[row["proposal_id"]] = row
        return row

    async def fake_get_prop(proposal_id, *, pool=None):
        return proposals_store.get(proposal_id)

    async def fake_apply_pb(proposal_id, **kwargs):
        key = (kwargs["manager_id"], kwargs["slug"])
        prev = playbooks_store.get(key)
        next_ver = (prev["version"] + 1) if prev else 1
        pb = {
            "playbook_id": kwargs.get("playbook_id") or "pb-new",
            "manager_id": kwargs["manager_id"],
            "slug": kwargs["slug"],
            "title": kwargs["title"],
            "trigger_keywords": list(kwargs.get("trigger_keywords") or []),
            "sop_markdown": kwargs["sop_markdown"],
            "required_tools": list(kwargs.get("required_tools") or []),
            "stakes_level": kwargs.get("stakes_level", "medium"),
            "enabled": bool(kwargs.get("enabled", True)),
            "version": next_ver,
            "updated_at": "2026-12-15T01:00:00Z",
        }
        playbooks_store[key] = pb
        prop = dict(proposals_store[proposal_id])
        prop["status"] = "applied"
        prop["reviewer_note"] = kwargs.get("reviewer_note", "")
        proposals_store[proposal_id] = prop
        return prop, pb

    async def fake_update_prop(proposal_id, *, status, reviewer_note=None, pool=None):
        prop = dict(proposals_store[proposal_id])
        prop["status"] = status
        if reviewer_note is not None:
            prop["reviewer_note"] = reviewer_note
        proposals_store[proposal_id] = prop
        return prop

    async def fake_get_ev(dedupe_key, *, pool=None):
        return events_store.get(dedupe_key)

    async def fake_rec_ev(**kwargs):
        dk = kwargs["dedupe_key"]
        if dk in events_store:
            return events_store[dk], False
        row = {
            "event_id": f"iev-{len(events_store) + 1}",
            "dedupe_key": dk,
            "source_kind": kwargs["source_kind"],
            "source_ref": kwargs.get("source_ref", ""),
            "subject_key": kwargs.get("subject_key", ""),
            "author_id": kwargs.get("author_id", ""),
            "is_self_bot": bool(kwargs.get("is_self_bot", False)),
            "routed_manager_id": kwargs.get("routed_manager_id"),
            "watch_id": kwargs.get("watch_id"),
            "decision": kwargs["decision"],
            "payload_summary": dict(kwargs.get("payload_summary") or {}),
            "created_at": "2026-12-15T00:00:00Z",
        }
        events_store[dk] = row
        return row, True

    monkeypatch.setattr(db_inbound, "find_playbook_for_proposal", fake_find_pb)
    monkeypatch.setattr(db_inbound, "create_learning_proposal", fake_create_prop)
    monkeypatch.setattr(db_inbound, "get_learning_proposal", fake_get_prop)
    monkeypatch.setattr(db_inbound, "apply_playbook_proposal_atomically", fake_apply_pb)
    monkeypatch.setattr(db_inbound, "update_learning_proposal_status", fake_update_prop)
    monkeypatch.setattr(db_inbound, "get_inbound_event_by_dedupe_key", fake_get_ev)
    monkeypatch.setattr(db_inbound, "record_inbound_event", fake_rec_ev)
    monkeypatch.setattr(db_autonomy, "list_watches", AsyncMock(return_value=[]))
    monkeypatch.setattr(db_autonomy, "get_owned_trigger_by_ref", AsyncMock(return_value=None))

    by_id = {op.operation_id: op for op in de3_domain.OPERATIONS}

    async def check():
        # GitHub ingest rejects bad HMAC signature with 403 FORBIDDEN.
        gh_payload = {
            "action": "opened",
            "repository": {"full_name": "acme/repo"},
            "sender": {"login": "alice", "type": "User"},
            "issues": None,
            "issue": {"id": 1, "number": 7, "title": "Bug", "state": "open"},
        }
        raw_body = json.dumps(gh_payload, separators=(",", ":"))
        with pytest.raises(PublicOpError) as bad_sig:
            await de3_domain.run(
                None,
                by_id["inbound_bus.github_ingest"],
                {
                    "event_type": "issues",
                    "payload": gh_payload,
                    "raw_body": raw_body,
                    "webhook_secret": "s3cr3t",
                    "signature_header": "sha256=" + ("0" * 64),
                    "routed_manager_id": "manager-ops",
                },
                api_v1.OPERATOR,
                {},
            )
        assert bad_sig.value.code is ErrorCode.FORBIDDEN

        # Valid signature dispatches cleanly.
        good_sig = github_connector.sign_github_payload("s3cr3t", raw_body)
        dispatched = await de3_domain.run(
            None,
            by_id["inbound_bus.github_ingest"],
            {
                "event_type": "issues",
                "payload": gh_payload,
                "delivery_id": "gh-ok-1",
                "raw_body": raw_body,
                "webhook_secret": "s3cr3t",
                "signature_header": good_sig,
                "routed_manager_id": "manager-ops",
            },
            api_v1.OPERATOR,
            {},
        )
        assert dispatched["decision"] == "dispatched"
        assert dispatched["event"]["subject_key"] == "github:acme/repo#7"

        # Create Playbook proposal (auto-reads current sop_markdown from DB).
        created = await de3_domain.run(
            None,
            by_id["learning_proposals.create"],
            {
                "manager_id": "manager-ops",
                "target_kind": "playbook",
                "target_ref": "incident-triage",
                "title": "Add latency check",
                "proposed_content": "1. Inspect logs.\n2. Check p99 latency.\n",
                "rationale": "Post-incident lesson",
            },
            api_v1.OPERATOR,
            {},
        )
        prop_id = created["proposal"]["proposal_id"]
        assert created["proposal"]["status"] == "pending"

        # Approve Playbook proposal -> bumps version from 1 -> 2 and marks applied.
        approved = await de3_domain.run(
            None,
            by_id["learning_proposals.decide"],
            {
                "proposal_id": prop_id,
                "decision": "approve",
                "reviewer_note": "LGTM",
            },
            api_v1.OPERATOR,
            {},
        )
        assert approved["proposal"]["status"] == "applied"
        assert approved["applied_playbook"]["version"] == 2
        assert "p99 latency" in approved["applied_playbook"]["sop_markdown"]

        # Create another proposal, mutate underlying Playbook, then verify 409 CONFLICT on drift!
        created2 = await de3_domain.run(
            None,
            by_id["learning_proposals.create"],
            {
                "manager_id": "manager-ops",
                "target_kind": "playbook",
                "target_ref": "incident-triage",
                "title": "Add rollback check",
                "proposed_content": "1. Inspect logs.\n2. Check p99 latency.\n3. Check rollback.\n",
            },
            api_v1.OPERATOR,
            {},
        )
        playbooks_store[("manager-ops", "incident-triage")]["sop_markdown"] = "Concurrent edit!\n"
        with pytest.raises(PublicOpError) as drift_err:
            await de3_domain.run(
                None,
                by_id["learning_proposals.decide"],
                {"proposal_id": created2["proposal"]["proposal_id"], "decision": "approve"},
                api_v1.OPERATOR,
                {},
            )
        assert drift_err.value.code is ErrorCode.CONFLICT

        # Knowledge note proposal approval marks approved + ready_for_vault_apply=True.
        note_created = await de3_domain.run(
            None,
            by_id["learning_proposals.create"],
            {
                "manager_id": "manager-ops",
                "target_kind": "knowledge_note",
                "target_ref": "ops/latency.md",
                "title": "Document p99 alert threshold",
                "current_content": "Threshold: 500ms\n",
                "proposed_content": "Threshold: 250ms\n",
            },
            api_v1.OPERATOR,
            {},
        )
        note_decided = await de3_domain.run(
            None,
            by_id["learning_proposals.decide"],
            {
                "proposal_id": note_created["proposal"]["proposal_id"],
                "decision": "approve",
                "reviewer_note": "Ready for vault diff",
            },
            api_v1.OPERATOR,
            {},
        )
        assert note_decided["proposal"]["status"] == "approved"
        assert note_decided["applied_playbook"] is None
        assert note_decided["ready_for_vault_apply"] is True

        # Missing proposal returns 404 NOT_FOUND.
        with pytest.raises(PublicOpError) as missing_err:
            await de3_domain.run(
                None,
                by_id["learning_proposals.decide"],
                {"proposal_id": "lp-does-not-exist", "decision": "reject"},
                api_v1.OPERATOR,
                {},
            )
        assert missing_err.value.code is ErrorCode.NOT_FOUND

    asyncio.run(check())
