"""Unit & contract tests for Digital Employee Core Engine (migration 2710).

Covers:
- Migration 2710 discovery, order, DDL, and idempotent pending/apply hooks;
- On-demand Playbook matcher, concise SOUL prompt assembly, and safe Role Templates;
- Durable EntityWatch state machine, 3-strike circuit breaker, human-takeover pause,
  bot allowlist filter, and Fingerprint-Guarded Action Gate (409 fingerprint_drifted);
- L0-L3 Trust Graduation policy evaluator (high/critical stakes floor), auto-demotion
  circuit breaker, and bounded zero-tool working-scratchpad Tidy-up + Undo;
- All 18 ``/api/v1/digital_employees/*`` operations and read-only mobile scope guards.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, entity_watch, mobile_auth, playbooks, trust_graduation
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import digital_employees as de_domain
from looper.db import digital_employee_autonomy as db_autonomy
from looper.db import migrations
from looper.db.migrations import digital_employee_autonomy as de_migration


# --- Migration 2710 ---


def test_migration_2710_discovered_and_declares_five_tables():
    discovered = migrations.discover()
    by_name = {m.name: m for m in discovered}
    assert "digital_employee_autonomy" in by_name
    mig = by_name["digital_employee_autonomy"]
    assert mig.order == 2710
    assert mig.pending_order == 2710

    for table in (
        "manager_playbooks",
        "manager_owned_triggers",
        "entity_watches",
        "manager_trust_policies",
        "manager_scratchpad_entries",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in mig.fresh_ddl
        assert f"DROP TABLE IF EXISTS {table}" in mig.rollback_ddl
    assert "CHECK (trigger_kind IN ('schedule', 'webhook'))" in mig.fresh_ddl
    assert "UNIQUE (trigger_kind, trigger_id)" in mig.fresh_ddl
    assert "UNIQUE (manager_id, action_class)" in mig.fresh_ddl


def test_migration_2710_pending_and_apply_are_idempotent():
    class _FakeConn:
        def __init__(self, *, applied: bool = False, existing_tables: set[str] | None = None):
            self.applied = applied
            self.existing_tables = set(existing_tables or ())
            self.executed: list[str] = []

        async def fetchval(self, query: str, *args):
            if "schema_migrations" in query:
                return self.applied
            if "to_regclass" in query:
                return args[0] in self.existing_tables
            raise AssertionError(f"unexpected query: {query}")

        async def execute(self, sql: str, *args):
            self.executed.append(sql)
            if "INSERT INTO schema_migrations" in sql:
                self.applied = True
            for tbl in de_migration._TABLES:
                if f"CREATE TABLE IF NOT EXISTS {tbl}" in sql:
                    self.existing_tables.add(tbl)

    async def check():
        conn = _FakeConn()
        assert await de_migration.pending(conn) is True
        assert await de_migration.apply(conn, sql="", state="") is True
        assert conn.applied is True
        assert len(conn.existing_tables) == 5
        # Second apply is a no-op.
        assert await de_migration.pending(conn) is False
        assert await de_migration.apply(conn, sql="", state="") is False

    asyncio.run(check())


# --- Playbooks & Role Templates ---


def test_select_relevant_playbooks_ranks_keywords_excludes_disabled_and_caps_budget():
    pbs = [
        playbooks.Playbook(
            playbook_id="pb-1",
            manager_id="mgr-1",
            slug="ci-triage",
            title="CI Failure Triage",
            trigger_keywords=("ci", "failing", "pytest"),
            sop_markdown="1. Read CI log.\n2. Run failing pytest target.",
            stakes_level="medium",
            enabled=True,
        ),
        playbooks.Playbook(
            playbook_id="pb-2",
            manager_id="mgr-1",
            slug="disabled-ci",
            title="Disabled CI Playbook",
            trigger_keywords=("ci", "failing", "pytest"),
            sop_markdown="Should never be selected.",
            stakes_level="low",
            enabled=False,
        ),
        playbooks.Playbook(
            playbook_id="pb-3",
            manager_id="mgr-1",
            slug="deploy-rollback",
            title="Deploy Rollback",
            trigger_keywords=("rollback", "5xx", "outage"),
            sop_markdown="A" * 5000,
            stakes_level="critical",
            enabled=True,
        ),
    ]

    # Empty query returns nothing instead of dumping all SOPs.
    assert playbooks.select_relevant_playbooks(pbs, "   ") == []

    # Matching query selects only enabled relevant playbook.
    matched = playbooks.select_relevant_playbooks(pbs, "Our CI check is failing in pytest")
    assert [m.playbook.slug for m in matched] == ["ci-triage"]
    assert set(matched[0].matched_keywords) == {"ci", "failing", "pytest"}
    assert matched[0].truncated is False

    # Oversized SOP is strictly bounded by max_chars.
    oversized = playbooks.select_relevant_playbooks(
        pbs, "5xx outage needs rollback", max_playbooks=3, max_chars=300
    )
    assert len(oversized) == 1
    assert oversized[0].playbook.slug == "deploy-rollback"
    assert oversized[0].truncated is True
    assert len(oversized[0].rendered_markdown) <= 300

    prompt = playbooks.build_soul_prompt(
        "Concise SOUL identity.", selected_playbooks=matched, max_soul_chars=200, max_playbook_chars=400
    )
    assert "Concise SOUL identity." in prompt
    assert "## Active Playbooks" in prompt
    assert "ci-triage" in prompt


def test_role_templates_include_read_only_investigator_and_pr_review_guardian():
    assert "read_only_investigator" in playbooks.ROLE_TEMPLATES
    assert "pr_review_guardian" in playbooks.ROLE_TEMPLATES

    inv = playbooks.get_role_template("read_only_investigator")
    assert inv.read_only is True
    assert len(inv.playbooks) >= 1
    # Every mutating policy in read_only_investigator requires L1 Gate confirmation.
    mutating = [tp for tp in inv.trust_policies if tp.stakes_level in ("high", "critical")]
    assert mutating
    for tp in mutating:
        decision = trust_graduation.evaluate_autonomy(
            {"stakes_level": tp.stakes_level, "autonomy_level": tp.autonomy_level}
        )
        assert decision.effective_autonomy is trust_graduation.AutonomyLevel.L1_CONFIRM
        assert decision.requires_gate is True

    # RFC 0001 check: templates contain zero hardcoded provider/model identifiers.
    serialized = str(playbooks.list_role_templates()).lower()
    for forbidden in ("claude-", "gpt-", "gemini-", "openai", "anthropic"):
        assert forbidden not in serialized


# --- EntityWatch State Machine & Fingerprint Gate ---


def test_entity_watch_transitions_3_strike_breaker_and_human_takeover():
    watch = entity_watch.EntityWatch(
        watch_id="ew-1",
        manager_id="mgr-pr",
        entity_kind="pull_request",
        entity_ref="org/repo#12",
        state=entity_watch.WatchState.WATCHING,
        last_fingerprint="sha-aaa",
        attempt_count=0,
        max_attempts=3,
        bot_allowlist=("github-actions[bot]", "codecov[bot]"),
    )

    # Valid transition: watching -> triaging -> acting.
    w1, tripped = entity_watch.transition_watch(watch, entity_watch.WatchState.TRIAGING)
    assert w1.state is entity_watch.WatchState.TRIAGING and tripped is False

    # Invalid transition: watching -> acting directly is rejected.
    with pytest.raises(entity_watch.InvalidWatchTransitionError):
        entity_watch.transition_watch(watch, entity_watch.WatchState.ACTING)

    # 3-strike auto-remediation circuit breaker.
    w2, tripped = entity_watch.record_remediation_attempt(w1, succeeded=False, reason="lint failed")
    assert w2.attempt_count == 1 and w2.state is entity_watch.WatchState.TRIAGING and tripped is False

    w3, tripped = entity_watch.record_remediation_attempt(w2, succeeded=False, reason="test failed")
    assert w3.attempt_count == 2 and w3.state is entity_watch.WatchState.TRIAGING and tripped is False

    w4, tripped = entity_watch.record_remediation_attempt(w3, succeeded=False, reason="build failed")
    assert w4.attempt_count == 3
    assert w4.state is entity_watch.WatchState.CIRCUIT_BROKEN
    assert tripped is True
    assert w4.metadata.get("escalate_to_gate") is True

    # Operator explicit reset returns to watching with attempts cleared.
    w5, tripped = entity_watch.transition_watch(
        w4, entity_watch.WatchState.WATCHING, reset_attempts=True, reason="operator reset"
    )
    assert w5.state is entity_watch.WatchState.WATCHING
    assert w5.attempt_count == 0
    assert tripped is False

    # Human-takeover auto-pause.
    paused = entity_watch.record_human_activity(w5, actor="maintainer", summary="pushed manual fix")
    assert paused.state is entity_watch.WatchState.HUMAN_TAKEOVER_PAUSED
    assert paused.human_takeover is True
    assert paused.metadata["human_takeover_actor"] == "maintainer"

    # Cannot jump directly from human_takeover_paused -> acting.
    with pytest.raises(entity_watch.InvalidWatchTransitionError):
        entity_watch.transition_watch(paused, entity_watch.WatchState.ACTING)

    # Operator resume clears human_takeover.
    resumed, _ = entity_watch.transition_watch(paused, entity_watch.WatchState.WATCHING)
    assert resumed.state is entity_watch.WatchState.WATCHING
    assert resumed.human_takeover is False


def test_entity_watch_bot_allowlist_and_fingerprint_gate():
    watch = entity_watch.EntityWatch(
        watch_id="ew-pr-9",
        manager_id="mgr-pr",
        entity_kind="pull_request",
        entity_ref="org/repo#9",
        state=entity_watch.WatchState.WAITING_GATE,
        last_fingerprint="deadbeef001",
        bot_allowlist=("GitHub-Actions[bot]", "@codecov[bot]"),
    )

    comments = [
        {"author": "alice", "is_bot": False, "body": "Please rename this variable."},
        {"author": "github-actions[bot]", "is_bot": True, "body": "CI failed on lint."},
        {"author": "noisy-marketing[bot]", "is_bot": True, "body": "Upgrade your plan!"},
        {"author": "codecov[bot]", "author_type": "bot", "body": "Coverage dropped 2%."},
    ]
    kept = entity_watch.filter_automated_comments(watch, comments)
    assert [c["author"] for c in kept] == ["alice", "github-actions[bot]", "codecov[bot]"]

    # Matching fingerprint succeeds.
    ok = entity_watch.verify_action_fingerprint(watch, "deadbeef001")
    assert ok == {
        "verified": True,
        "watch_id": "ew-pr-9",
        "fingerprint": "deadbeef001",
        "state": "waiting_gate",
        "action_permitted": True,
    }

    # Drifted fingerprint raises typed FingerprintDriftError.
    with pytest.raises(entity_watch.FingerprintDriftError) as exc_info:
        entity_watch.verify_action_fingerprint(watch, "stale000")
    assert exc_info.value.code == "fingerprint_drifted"
    assert exc_info.value.expected_fingerprint == "stale000"
    assert exc_info.value.actual_fingerprint == "deadbeef001"


# --- Trust Graduation & Scratchpad Tidy-up ---


def test_trust_graduation_high_critical_clamp_and_auto_demotion():
    # Even if configured at L3_silent, high & critical stakes are strictly clamped to L1_confirm.
    high_policy = trust_graduation.TrustPolicy(
        policy_id="tp-1",
        manager_id="mgr-1",
        action_class="prod_deploy",
        stakes_level=trust_graduation.StakesLevel.HIGH,
        autonomy_level=trust_graduation.AutonomyLevel.L3_SILENT,
        auto_demote_threshold=2,
    )
    decision = trust_graduation.evaluate_autonomy(high_policy)
    assert decision.effective_autonomy is trust_graduation.AutonomyLevel.L1_CONFIRM
    assert decision.requires_gate is True
    assert decision.clamped_by_stakes is True

    # Call-time critical stakes clamp even a low-stakes policy.
    low_policy = trust_graduation.TrustPolicy(
        policy_id="tp-2",
        manager_id="mgr-1",
        action_class="post_summary",
        stakes_level=trust_graduation.StakesLevel.LOW,
        autonomy_level=trust_graduation.AutonomyLevel.L2_ACT_NOTIFY,
        auto_demote_threshold=2,
    )
    normal_dec = trust_graduation.evaluate_autonomy(low_policy, "low")
    assert normal_dec.effective_autonomy is trust_graduation.AutonomyLevel.L2_ACT_NOTIFY
    assert normal_dec.requires_gate is False
    assert normal_dec.clamped_by_stakes is False

    crit_dec = trust_graduation.evaluate_autonomy(low_policy, "critical")
    assert crit_dec.effective_autonomy is trust_graduation.AutonomyLevel.L1_CONFIRM
    assert crit_dec.requires_gate is True
    assert crit_dec.clamped_by_stakes is True

    # L0_suggest stays L0_suggest (strictly stricter than L1_confirm).
    l0_high = trust_graduation.TrustPolicy(
        policy_id="tp-3",
        manager_id="mgr-1",
        action_class="delete_branch",
        stakes_level=trust_graduation.StakesLevel.CRITICAL,
        autonomy_level=trust_graduation.AutonomyLevel.L0_SUGGEST,
    )
    l0_dec = trust_graduation.evaluate_autonomy(l0_high)
    assert l0_dec.effective_autonomy is trust_graduation.AutonomyLevel.L0_SUGGEST
    assert l0_dec.clamped_by_stakes is False

    # Consecutive rejections/failures trigger automatic demotion circuit breaker.
    r1 = trust_graduation.record_trust_outcome(low_policy, outcome="rejected")
    assert r1.demoted is False
    assert r1.policy.consecutive_rejections == 1
    assert r1.policy.autonomy_level is trust_graduation.AutonomyLevel.L2_ACT_NOTIFY

    r2 = trust_graduation.record_trust_outcome(r1.policy, outcome="rolled_back")
    assert r2.demoted is True
    assert r2.previous_autonomy is trust_graduation.AutonomyLevel.L2_ACT_NOTIFY
    assert r2.new_autonomy is trust_graduation.AutonomyLevel.L1_CONFIRM
    assert r2.policy.consecutive_rejections == 0

    # Approvals increment successes and report promotion eligibility only when stakes allow.
    pol = r2.policy
    for _ in range(5):
        res = trust_graduation.record_trust_outcome(pol, outcome="approved", promotion_threshold=5)
        pol = res.policy
    assert res.promotion_eligible is True
    assert pol.consecutive_successes == 5

    # High-stakes policy at L1_confirm is never reported promotion_eligible above L1.
    high_l1 = trust_graduation.TrustPolicy(
        policy_id="tp-4",
        manager_id="mgr-1",
        action_class="code_push",
        stakes_level=trust_graduation.StakesLevel.HIGH,
        autonomy_level=trust_graduation.AutonomyLevel.L1_CONFIRM,
        consecutive_successes=10,
    )
    res_high = trust_graduation.record_trust_outcome(high_l1, outcome="approved", promotion_threshold=5)
    assert res_high.promotion_eligible is False


def test_scratchpad_tidy_plan_and_undo_preserve_pinned_and_reverse_cleanly():
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    entries = [
        # Pinned old entry -> MUST NEVER be archived.
        {
            "entry_id": "sp-pinned",
            "manager_id": "mgr-1",
            "key": "invariants",
            "content": "Always verify SHA",
            "pinned": True,
            "archived": False,
            "updated_at": now - timedelta(days=90),
        },
        # Duplicate key: older duplicate archived, newer kept.
        {
            "entry_id": "sp-dup-old",
            "manager_id": "mgr-1",
            "key": "pr-42-notes",
            "content": "old notes",
            "pinned": False,
            "archived": False,
            "updated_at": now - timedelta(days=2),
        },
        {
            "entry_id": "sp-dup-new",
            "manager_id": "mgr-1",
            "key": "pr-42-notes",
            "content": "new notes",
            "pinned": False,
            "archived": False,
            "updated_at": now - timedelta(hours=1),
        },
        # Stale entry (> 14 days) -> archived.
        {
            "entry_id": "sp-stale",
            "manager_id": "mgr-1",
            "key": "old-incident",
            "content": "resolved weeks ago",
            "pinned": False,
            "archived": False,
            "updated_at": now - timedelta(days=20),
        },
        # Fresh entries exceeding max_active=3 (1 pinned + 2 newest unpinned kept, oldest unpinned archived).
        {
            "entry_id": "sp-fresh-older",
            "manager_id": "mgr-1",
            "key": "task-a",
            "content": "older fresh",
            "pinned": False,
            "archived": False,
            "updated_at": now - timedelta(days=3),
        },
        {
            "entry_id": "sp-fresh-newest",
            "manager_id": "mgr-1",
            "key": "task-b",
            "content": "newest fresh",
            "pinned": False,
            "archived": False,
            "updated_at": now - timedelta(minutes=10),
        },
    ]

    plan = trust_graduation.plan_scratchpad_tidy(
        entries, max_active=3, stale_days=14, now=now, batch_id="tidy-test01"
    )
    assert plan.total_active_before == 6
    assert plan.total_active_after == 3
    assert set(plan.kept_entry_ids) == {"sp-pinned", "sp-dup-new", "sp-fresh-newest"}
    assert set(plan.archive_entry_ids) == {"sp-dup-old", "sp-stale", "sp-fresh-older"}
    assert plan.reasons["sp-dup-old"] == "duplicate_key"
    assert plan.reasons["sp-stale"] == "stale"
    assert plan.reasons["sp-fresh-older"] == "over_max_active"

    applied = trust_graduation.apply_tidy_plan_entries(entries, plan)
    archived_by_id = {e.entry_id: e for e in applied}
    assert archived_by_id["sp-pinned"].archived is False
    assert archived_by_id["sp-stale"].archived is True
    assert archived_by_id["sp-stale"].tidy_batch_id == "tidy-test01"

    restored = trust_graduation.revert_tidy_batch_entries(applied, "tidy-test01")
    assert all(not e.archived and e.tidy_batch_id is None for e in restored)


# --- API v1 Domain & Mobile Auth ---


def test_digital_employees_v1_operations_registered_and_read_only_guarded():
    ops = {op.operation_id: op for op in api_v1.operations() if op.operation_id.startswith("digital_employees.")}
    expected_read = {
        "digital_employees.playbooks_list",
        "digital_employees.playbooks_match",
        "digital_employees.triggers_list",
        "digital_employees.watches_list",
        "digital_employees.watches_verify_fingerprint",
        "digital_employees.trust_list",
        "digital_employees.role_templates_list",
        "digital_employees.generate_warroom",
        "digital_employees.generate_meeting_brief",
        "digital_employees.blueprint_export",
        "digital_employees.soul_assembly",
    }
    expected_write = {
        "digital_employees.playbooks_upsert",
        "digital_employees.playbooks_delete",
        "digital_employees.triggers_bind",
        "digital_employees.triggers_unbind",
        "digital_employees.watches_upsert",
        "digital_employees.watches_transition",
        "digital_employees.watches_poll",
        "digital_employees.trust_set",
        "digital_employees.trust_record_outcome",
        "digital_employees.apply_role_template",
        "digital_employees.scratchpad_tidy",
        "digital_employees.scratchpad_undo",
        "digital_employees.consolidate_managers",
        "digital_employees.split_to_backoffice",
        "digital_employees.blueprint_import",
        "digital_employees.blueprint_rollback",
    }
    assert set(ops) == expected_read | expected_write
    for op_id, op in ops.items():
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE
        if op_id in expected_write:
            assert op_id in mobile_auth._READ_ONLY_DENIED_OPS
            assert mobile_auth.is_read_only_allowed(op) is False
        else:
            assert mobile_auth.is_read_only_allowed(op) is True


def test_v1_domain_handlers_fingerprint_drift_409_and_core_flows(monkeypatch):
    op_by_id = {op.operation_id: op for op in de_domain.OPERATIONS}

    sample_watch = {
        "watch_id": "ew-77",
        "manager_id": "mgr-pr",
        "entity_kind": "pull_request",
        "entity_ref": "org/repo#77",
        "state": "waiting_gate",
        "last_fingerprint": "sha-current",
        "attempt_count": 2,
        "max_attempts": 3,
        "human_takeover": False,
        "bot_allowlist": ["github-actions[bot]"],
        "metadata": {},
        "updated_at": "2026-12-15T00:00:00+00:00",
        "created_at": "2026-12-15T00:00:00+00:00",
    }
    monkeypatch.setattr(db_autonomy, "get_watch", AsyncMock(return_value=sample_watch))

    async def run_checks():
        # 1. Fingerprint drift raises PublicOpError(FINGERPRINT_DRIFTED) -> HTTP 409 Conflict.
        with pytest.raises(PublicOpError) as drifted:
            await de_domain.run(
                None,
                op_by_id["digital_employees.watches_verify_fingerprint"],
                {"watch_id": "ew-77", "expected_fingerprint": "sha-old"},
                api_v1.OPERATOR,
                {},
            )
        assert drifted.value.code is ErrorCode.FINGERPRINT_DRIFTED
        status, body = api_v1.error(drifted.value.code, str(drifted.value), details=drifted.value.details)
        assert status == "409 Conflict"
        assert body["error"]["code"] == "fingerprint_drifted"
        assert body["error"]["details"]["actual_fingerprint"] == "sha-current"

        # 2. 3-strike circuit breaker triggers on watches_transition with increment_attempt=True.
        persisted_watch = {**sample_watch, "state": "circuit_broken", "attempt_count": 3}
        monkeypatch.setattr(db_autonomy, "update_watch", AsyncMock(return_value=persisted_watch))
        res = await de_domain.run(
            None,
            op_by_id["digital_employees.watches_transition"],
            {"watch_id": "ew-77", "target_state": "acting", "increment_attempt": True, "reason": "3rd failure"},
            api_v1.OPERATOR,
            {},
        )
        assert res["circuit_breaker_tripped"] is True
        assert res["watch"]["state"] == "circuit_broken"

        # 3. Exclusive trigger ownership conflict maps to 409 Conflict.
        monkeypatch.setattr(
            db_autonomy,
            "bind_owned_trigger",
            AsyncMock(side_effect=PermissionError("webhook 'wh-1' is already owned by manager 'mgr-other'")),
        )
        with pytest.raises(PublicOpError) as conflict:
            await de_domain.run(
                None,
                op_by_id["digital_employees.triggers_bind"],
                {"manager_id": "mgr-pr", "trigger_kind": "webhook", "trigger_id": "wh-1"},
                api_v1.OPERATOR,
                {},
            )
        assert conflict.value.code is ErrorCode.CONFLICT

        # 4. apply_role_template populates playbooks and trust policies.
        monkeypatch.setattr(
            db_autonomy,
            "upsert_playbook",
            AsyncMock(side_effect=lambda **kw: {
                "playbook_id": f"pb-{kw['slug']}",
                "manager_id": kw["manager_id"],
                "slug": kw["slug"],
                "title": kw["title"],
                "trigger_keywords": list(kw["trigger_keywords"]),
                "sop_markdown": kw["sop_markdown"],
                "required_tools": list(kw["required_tools"]),
                "stakes_level": kw["stakes_level"],
                "enabled": True,
                "version": 1,
                "updated_at": None,
            }),
        )
        monkeypatch.setattr(
            db_autonomy,
            "upsert_trust_policy",
            AsyncMock(side_effect=lambda **kw: {
                "policy_id": f"tp-{kw['action_class']}",
                "manager_id": kw["manager_id"],
                "action_class": kw["action_class"],
                "stakes_level": kw["stakes_level"],
                "autonomy_level": kw["autonomy_level"],
                "consecutive_successes": kw["consecutive_successes"],
                "consecutive_rejections": kw["consecutive_rejections"],
                "auto_demote_threshold": kw["auto_demote_threshold"],
                "updated_at": None,
            }),
        )
        applied = await de_domain.run(
            None,
            op_by_id["digital_employees.apply_role_template"],
            {"manager_id": "mgr-ops", "template_id": "read_only_investigator"},
            api_v1.OPERATOR,
            {},
        )
        assert applied["template"]["template_id"] == "read_only_investigator"
        assert len(applied["playbooks"]) == 2
        assert len(applied["trust_policies"]) == 3

        # 5. scratchpad_tidy + scratchpad_undo round-trip via domain handlers.
        old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        monkeypatch.setattr(
            db_autonomy,
            "list_scratchpad_entries",
            AsyncMock(return_value=[
                {
                    "entry_id": "sp-old-1",
                    "manager_id": "mgr-ops",
                    "key": "stale-note",
                    "content": "old",
                    "pinned": False,
                    "archived": False,
                    "tidy_batch_id": None,
                    "updated_at": old_ts,
                    "created_at": old_ts,
                }
            ]),
        )
        monkeypatch.setattr(
            db_autonomy,
            "apply_scratchpad_tidy_batch",
            AsyncMock(return_value=[{"entry_id": "sp-old-1"}]),
        )
        tidy = await de_domain.run(
            None,
            op_by_id["digital_employees.scratchpad_tidy"],
            {"manager_id": "mgr-ops", "max_active": 50, "stale_days": 14},
            api_v1.OPERATOR,
            {},
        )
        assert tidy["archived_count"] == 1
        assert tidy["archive_entry_ids"] == ["sp-old-1"]

        monkeypatch.setattr(
            db_autonomy,
            "undo_scratchpad_tidy_batch",
            AsyncMock(return_value=[{"entry_id": "sp-old-1"}]),
        )
        undone = await de_domain.run(
            None,
            op_by_id["digital_employees.scratchpad_undo"],
            {"batch_id": tidy["batch_id"], "manager_id": "mgr-ops"},
            api_v1.OPERATOR,
            {},
        )
        assert undone["restored_count"] == 1
        assert undone["restored_entry_ids"] == ["sp-old-1"]

    asyncio.run(run_checks())
