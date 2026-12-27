"""Unit tests for M1 Track C code-level Contract Gates and DecisionLedger (no DB required)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from looper.agents import api_v1, contract_gates, mobile_auth
from looper.db import contract_gates as db_contract_gates

_NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def _pkg(**overrides):
    base = {
        "package_id": "cpkg_0123456789ab",
        "repo": "foolzzz/looper",
        "branch": "codex/m1-track-c-contract-gates",
        "head_sha": "abcdef1234567",
        "changed_paths": ["looper/agents/contract_gates.py", "tests/test_contract_gates.py"],
        "executed_ci_jobs_count": 4,
        "ci_green": True,
        "review_clean": True,
        "open_review_threads": 0,
        "behaviour_change": False,
        "security_relevant": False,
    }
    base.update(overrides)
    return base


def _policy(policy: str = "confirm_each", **overrides):
    base = {
        "repo": "foolzzz/looper",
        "policy": policy,
        "require_ci_green": True,
        "require_review_clean": True,
        "protected_paths": [],
    }
    base.update(overrides)
    return base


def _preapproval(**overrides):
    base = {
        "preapproval_id": "mpre_0123456789ab",
        "repo": "foolzzz/looper",
        "branch_pattern": "codex/*",
        "allowed_paths": ["looper/agents/**", "tests/**"],
        "max_files_changed": 20,
        "status": "active",
        "expires_at": (_NOW + timedelta(days=3)).isoformat(),
    }
    base.update(overrides)
    return base


# --- Hard baseline checks (non-waivable) ---


def test_fake_green_ci_zero_jobs_is_blocked_even_under_direct_policy():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(executed_ci_jobs_count=0, ci_green=True, review_clean=True),
        _policy("direct"),
        now=_NOW,
    )
    assert ev.gate_decision == "blocked"
    assert ev.allowed is False
    assert "no_ci_jobs_executed" in ev.gate_reasons


def test_ci_not_green_and_unresolved_review_threads_are_blocked():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(executed_ci_jobs_count=3, ci_green=False, review_clean=False, open_review_threads=2),
        _policy("direct"),
        now=_NOW,
    )
    assert ev.gate_decision == "blocked"
    assert ev.gate_reasons == ("ci_not_green", "unresolved_review_threads")


def test_open_review_threads_blocks_even_when_review_clean_flag_is_true():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(review_clean=True, open_review_threads=1),
        _policy("direct"),
        now=_NOW,
    )
    assert ev.gate_decision == "blocked"
    assert ev.gate_reasons == ("unresolved_review_threads",)


# --- High-risk mandatory overrides ---


@pytest.mark.parametrize("policy_name", ["direct", "preapproved"])
def test_security_relevant_overrides_all_policies(policy_name):
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(security_relevant=True),
        _policy(policy_name),
        _preapproval(),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.allowed is False
    assert "security_relevant_change" in ev.gate_reasons


@pytest.mark.parametrize("policy_name", ["direct", "preapproved"])
def test_behaviour_change_overrides_all_policies(policy_name):
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(behaviour_change=True),
        _policy(policy_name),
        _preapproval(),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.allowed is False
    assert "behaviour_change_detected" in ev.gate_reasons


@pytest.mark.parametrize("policy_name", ["direct", "preapproved"])
def test_protected_paths_override_all_policies(policy_name):
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/agents/mobile_auth.py"]),
        _policy(policy_name, protected_paths=["looper/db/migrations/**", "looper/agents/*auth*.py"]),
        _preapproval(allowed_paths=["looper/**"]),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.gate_reasons == ("protected_path_touched",)
    assert ev.matched_protected_paths == ("looper/agents/mobile_auth.py",)


@pytest.mark.parametrize("bad_path", ["../secret.py", "/etc/passwd", "looper/../.env", "a\\b.py"])
def test_path_traversal_and_absolute_paths_are_rejected(bad_path):
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=[bad_path]),
        _policy("direct"),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert "invalid_changed_path" in ev.gate_reasons


# --- Policy-specific rules ---


def test_default_confirm_each_policy_always_requires_confirmation():
    default_pol = contract_gates.default_repo_policy("Foolzzz/Looper")
    assert default_pol["repo"] == "foolzzz/looper"
    assert default_pol["policy"] == "confirm_each"
    assert default_pol["is_default"] is True

    ev = contract_gates.evaluate_merge_gate_rules(_pkg(), default_pol, now=_NOW)
    assert ev.gate_decision == "needs_you"
    assert ev.gate_reasons == ("repo_policy_confirm_each",)


def test_direct_policy_allows_clean_low_risk_package():
    ev = contract_gates.evaluate_merge_gate_rules(_pkg(), _policy("direct"), now=_NOW)
    assert ev.gate_decision == "allowed"
    assert ev.allowed is True
    assert ev.gate_reasons == ()


def test_preapproved_policy_allows_when_all_paths_in_scope():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/agents/contract_gates.py", "tests/test_contract_gates.py"]),
        _policy("preapproved"),
        _preapproval(allowed_paths=["looper/agents/**", "tests/**"]),
        now=_NOW,
    )
    assert ev.gate_decision == "allowed"
    assert ev.allowed is True
    assert ev.mark_preapproval_exceeded is False


def test_preapproved_policy_marks_exceeded_when_path_out_of_scope():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/agents/contract_gates.py", "web/src/pages/work.tsx"]),
        _policy("preapproved"),
        _preapproval(allowed_paths=["looper/agents/**", "tests/**"]),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.gate_reasons == ("preapproval_paths_exceeded",)
    assert ev.mark_preapproval_exceeded is True
    assert ev.exceeded_paths == ("web/src/pages/work.tsx",)


def test_preapproved_policy_marks_exceeded_when_file_count_over_limit():
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/agents/a.py", "looper/agents/b.py", "looper/agents/c.py"]),
        _policy("preapproved"),
        _preapproval(allowed_paths=["looper/agents/**"], max_files_changed=2),
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.gate_reasons == ("preapproval_paths_exceeded",)
    assert ev.mark_preapproval_exceeded is True


@pytest.mark.parametrize(
    "preapproval_override",
    [
        None,
        {"status": "revoked"},
        {"status": "consumed"},
        {"status": "exceeded"},
        {"expires_at": (_NOW - timedelta(seconds=1)).isoformat()},
        {"branch_pattern": "release/*"},
    ],
)
def test_preapproved_policy_rejects_missing_inactive_expired_or_branch_mismatch(preapproval_override):
    pre = None if preapproval_override is None else _preapproval(**preapproval_override)
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(branch="codex/m1-track-c-contract-gates"),
        _policy("preapproved"),
        pre,
        now=_NOW,
    )
    assert ev.gate_decision == "needs_you"
    assert ev.gate_reasons == ("no_active_preapproval",)
    assert ev.mark_preapproval_exceeded is False


# --- DecisionLedger auto-demotion ---


@pytest.mark.parametrize(
    "requested,expected_applied,expected_outcome",
    [
        ("L3_silent", "L2_act_notify", "executed"),
        ("L2_act_notify", "L1_confirm", "escalated_needs_you"),
        ("L1_confirm", "L0_suggest", "escalated_needs_you"),
        ("L0_suggest", "L0_suggest", "escalated_needs_you"),
    ],
)
def test_decision_ledger_basis_none_always_demotes_one_tier(requested, expected_applied, expected_outcome):
    result = contract_gates.enforce_decision_policy(requested, "none")
    assert result.level_applied == expected_applied
    assert result.demoted is True
    assert result.demote_reason == "no_basis_auto_demote"
    assert result.outcome == expected_outcome


@pytest.mark.parametrize("basis_kind", ["rule", "grant", "precedent"])
def test_decision_ledger_with_valid_basis_preserves_level(basis_kind):
    result = contract_gates.enforce_decision_policy("L2_act_notify", basis_kind)
    assert result.level_applied == "L2_act_notify"
    assert result.demoted is False
    assert result.demote_reason == ""
    assert result.outcome == "executed"
    assert result.allowed is True


# --- Input normalization & API contract checks ---


def test_repo_and_sha_normalization():
    assert db_contract_gates.normalize_repo("  Foolzzz/Looper ") == "foolzzz/looper"
    with pytest.raises(ValueError):
        db_contract_gates.normalize_repo("not-a-repo")
    assert db_contract_gates.normalize_head_sha("ABCDEF1234") == "abcdef1234"
    with pytest.raises(ValueError):
        db_contract_gates.normalize_head_sha("short")


def test_contract_gates_v1_operations_registered_and_mobile_scope_enforced():
    expected_ops = {
        "contract_gates.policy_get": ("read", False),
        "contract_gates.policy_set": ("high", True),
        "contract_gates.preapproval_create": ("write", True),
        "contract_gates.preapproval_revoke": ("write", True),
        "contract_gates.preapproval_list": ("read", False),
        "contract_gates.package_submit": ("write", True),
        "contract_gates.evaluate_merge": ("write", True),
        "contract_gates.decisions_list": ("read", False),
    }
    by_id = {op.operation_id: op for op in api_v1.operations()}
    for op_id, (risk, denied_for_read_only) in expected_ops.items():
        op = by_id[op_id]
        assert op.risk == risk
        if denied_for_read_only:
            assert op_id in mobile_auth._READ_ONLY_DENIED_OPS
        else:
            assert op_id not in mobile_auth._READ_ONLY_DENIED_OPS
