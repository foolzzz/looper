"""Unit tests for N2 Track A: browser verification assertions, evidence schema, and ChangePackage gate."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from looper import cli
from looper.agents import acceptance_evidence, api_v1, contract_gates, mobile_auth
from looper.agents.browser import browser_settings, cli_commands
from looper.agents.browser.driver import FakeBrowserDriver, FakePage
from looper.agents.browser.policy import ElementFacts
from looper.agents.browser.snapshot import build_snapshot
from looper.agents.browser.verifier import (
    BROWSER_EVIDENCE_SCHEMA_VERSION,
    build_browser_verification_evidence,
    evaluate_assertions,
    run_verification,
)

_NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)


def _fresh_evidence(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": BROWSER_EVIDENCE_SCHEMA_VERSION,
        "run_id": "bvr_a1b2c3d4e5f6",
        "tab_id": "ebt_0123456789ab",
        "worktree_key": "feat/checkout-ui",
        "target_url": "http://127.0.0.1:3000/checkout",
        "final_url": "http://127.0.0.1:3000/checkout",
        "verdict": "pass",
        "console_error_cnt": 0,
        "network_error_cnt": 0,
        "network_5xx_cnt": 0,
        "assertions_total": 2,
        "assertions_passed": 2,
        "failed_reasons": [],
        "screenshot_path": "/tmp/evidence/bvr_a1b2c3d4e5f6/fullpage.png",
        "evidence_dir": "/tmp/evidence/bvr_a1b2c3d4e5f6",
        "duration_ms": 420,
        "verified_at": (_NOW - timedelta(minutes=10)).isoformat(),
    }
    base.update(overrides)
    return base


def _pkg(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "package_id": "cpkg_0123456789ab",
        "repo": "foolzzz/looper",
        "branch": "codex/n2-track-a-browser-evidence",
        "head_sha": "abcdef1234567",
        "changed_paths": ["web/src/components/checkout.tsx"],
        "executed_ci_jobs_count": 4,
        "ci_green": True,
        "review_clean": True,
        "open_review_threads": 0,
        "behaviour_change": False,
        "security_relevant": False,
        "browser_verification_run_id": None,
        "browser_verification_evidence": None,
    }
    base.update(overrides)
    return base


def _policy(policy: str = "direct", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "repo": "foolzzz/looper",
        "policy": policy,
        "require_ci_green": True,
        "require_review_clean": True,
        "protected_paths": [],
        "require_browser_verification": False,
        "browser_verification_paths": [],
    }
    base.update(overrides)
    return base


# --- Declarative DOM/AX assertions ---


def test_evaluate_assertions_covers_all_five_kinds_and_redacts_sensitive_inputs() -> None:
    snap = build_snapshot(
        url="http://127.0.0.1:3000/checkout?step=2",
        title="Checkout Summary",
        raw_elements=[
            ElementFacts(ref="e1", role="button", tag="button", name="Place Order"),
            ElementFacts(ref="e2", role="button", tag="button", name="Cancel"),
            ElementFacts(
                ref="e3",
                role="textbox",
                tag="input",
                name="Password",
                input_type="password",
                value="super-secret-pw",
            ),
            ElementFacts(ref="e4", role="textbox", tag="input", name="Coupon", value="SAVE20"),
        ],
    )

    results = evaluate_assertions(
        snap,
        [
            {"kind": "text_present", "value": "checkout summary"},
            {"kind": "text_present", "value": "SAVE20"},
            {"kind": "text_absent", "value": "Unhandled Runtime Error"},
            {"kind": "role_name_present", "role": "button", "name": "place order"},
            {"kind": "url_matches", "value": "http://127.0.0.1:3000/checkout*"},
            {"kind": "element_count_gte", "role": "button", "min_count": 2},
            # Sensitive password input value must never be matched by text_present.
            {"kind": "text_present", "value": "super-secret-pw"},
            # Unsupported kind fails closed.
            {"kind": "eval_js", "value": "1+1"},
        ],
    )
    assert [r["passed"] for r in results] == [True, True, True, True, True, True, False, False]
    assert "unsupported assertion kind" in results[-1]["detail"]


def test_run_verification_with_assertions_produces_schema_v1_evidence(tmp_path: Path) -> None:
    page = FakePage(
        url="http://127.0.0.1:3000/checkout",
        title="Checkout",
        elements=[
            ElementFacts(ref="e1", role="button", tag="button", name="Pay Now"),
            ElementFacts(ref="e2", role="heading", tag="h1", name="Order Total"),
        ],
    )
    driver = FakeBrowserDriver({"http://127.0.0.1:3000/checkout": page})

    async def _exercise() -> None:
        nav = await driver.open_tab("sess", "http://127.0.0.1:3000/checkout")
        res_pass = await run_verification(
            driver=driver,
            session_key="sess",
            tab_id=nav.tab_id,
            target_url="http://127.0.0.1:3000/checkout",
            runtime_root=tmp_path,
            worktree_key="feat/checkout-ui",
            allowed_hosts=("127.0.0.1",),
            assertions=[
                {"kind": "text_present", "value": "Order Total"},
                {"kind": "text_absent", "value": "500 Internal Server Error"},
                {"kind": "role_name_present", "role": "button", "name": "Pay Now"},
                {"kind": "url_matches", "value": "http://127.0.0.1:3000/checkout"},
                {"kind": "element_count_gte", "role": "button", "min_count": 1},
            ],
        )
        assert res_pass["ok"] is True
        assert res_pass["verdict"] == "pass"
        assert res_pass["assertions_total"] == 5
        assert res_pass["assertions_passed"] == 5
        ev = res_pass["browser_verification_evidence"]
        assert ev["schema_version"] == 1
        assert ev["run_id"] == res_pass["run_id"]
        assert ev["verdict"] == "pass"
        assert ev["console_error_cnt"] == 0
        assert ev["network_5xx_cnt"] == 0
        assert ev["assertions_total"] == 5
        assert ev["assertions_passed"] == 5
        assert ev["screenshot_path"].endswith("fullpage.png")
        assert ev["verified_at"]
        # Security: evidence must never embed raw snapshot/console/network content.
        assert "fenced_snapshot" not in ev
        assert "fenced_console" not in ev
        assert "fenced_network" not in ev

        res_fail = await run_verification(
            driver=driver,
            session_key="sess",
            tab_id=nav.tab_id,
            target_url="http://127.0.0.1:3000/checkout",
            runtime_root=tmp_path,
            worktree_key="feat/checkout-ui",
            allowed_hosts=("127.0.0.1",),
            assertions=[
                {"kind": "text_present", "value": "Nonexistent Banner"},
            ],
        )
        assert res_fail["ok"] is True
        assert res_fail["verdict"] == "fail"
        assert res_fail["assertions_total"] == 1
        assert res_fail["assertions_passed"] == 0
        assert any("text_present" in r for r in res_fail["failed_reasons"])
        assert res_fail["browser_verification_evidence"]["verdict"] == "fail"

    asyncio.run(_exercise())


def test_build_browser_verification_evidence_from_db_row_shape() -> None:
    db_row = {
        "run_id": "bvr_db1234567890",
        "tab_id": "ebt_tab123456789",
        "worktree_key": "wt/ui",
        "target_url": "http://127.0.0.1:3000/",
        "final_url": "http://127.0.0.1:3000/home",
        "verdict": "fail",
        "console_error_cnt": 2,
        "network_error_cnt": 3,
        "evidence_dir": "/tmp/ev",
        "screenshot_path": "/tmp/ev/fullpage.png",
        "duration_ms": 910,
        "created_at": _NOW.isoformat(),
        "summary_json": {
            "network_5xx_cnt": 1,
            "assertions_total": 3,
            "assertions_passed": 2,
            "failed_reasons": ["2 console error(s)", "1 network 5xx/failed request(s)"],
        },
    }
    ev = build_browser_verification_evidence(db_row)
    assert ev["schema_version"] == 1
    assert ev["run_id"] == "bvr_db1234567890"
    assert ev["console_error_cnt"] == 2
    assert ev["network_error_cnt"] == 3
    assert ev["network_5xx_cnt"] == 1
    assert ev["assertions_total"] == 3
    assert ev["assertions_passed"] == 2
    assert ev["verified_at"] == _NOW.isoformat()
    assert len(ev["failed_reasons"]) == 2


# --- Contract Gate deterministic browser verification rules ---


def test_default_repo_policy_disables_browser_verification_zero_false_positives() -> None:
    default_pol = contract_gates.default_repo_policy("Foolzzz/Looper")
    assert default_pol["require_browser_verification"] is False
    assert default_pol["browser_verification_paths"] == []

    # Direct policy without browser verification requirement passes with zero browser evidence.
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["web/src/App.tsx"], browser_verification_evidence=None),
        _policy("direct", require_browser_verification=False),
        now=_NOW,
    )
    assert ev.gate_decision == "allowed"
    assert ev.allowed is True


def test_browser_gate_path_scoping_skips_backend_only_prs() -> None:
    pol = _policy(
        "direct",
        require_browser_verification=True,
        browser_verification_paths=["web/src/**", "desktop/src/**"],
    )
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/agents/contract_gates.py"], browser_verification_evidence=None),
        pol,
        now=_NOW,
    )
    assert ev.gate_decision == "allowed"
    assert ev.allowed is True


def test_browser_gate_blocks_missing_or_failed_evidence_and_escalates_stale() -> None:
    pol = _policy(
        "direct",
        require_browser_verification=True,
        browser_verification_paths=["web/src/**"],
    )

    # 1. Missing evidence -> blocked
    ev_missing = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=None), pol, now=_NOW
    )
    assert ev_missing.gate_decision == "blocked"
    assert ev_missing.gate_reasons == ("browser_verification_missing",)

    # 2. verdict != pass -> blocked
    ev_fail_verdict = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=_fresh_evidence(verdict="fail")), pol, now=_NOW
    )
    assert ev_fail_verdict.gate_decision == "blocked"
    assert ev_fail_verdict.gate_reasons == ("browser_verification_failed",)

    # 3. console_error_cnt > 0 even if verdict claims pass -> blocked
    ev_console = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=_fresh_evidence(verdict="pass", console_error_cnt=1)),
        pol,
        now=_NOW,
    )
    assert ev_console.gate_decision == "blocked"
    assert ev_console.gate_reasons == ("browser_verification_failed",)

    # 4. network_5xx_cnt > 0 even if verdict claims pass -> blocked
    ev_5xx = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=_fresh_evidence(verdict="pass", network_5xx_cnt=1)),
        pol,
        now=_NOW,
    )
    assert ev_5xx.gate_decision == "blocked"
    assert ev_5xx.gate_reasons == ("browser_verification_failed",)

    # 5. assertions_passed < assertions_total -> blocked
    ev_assert = contract_gates.evaluate_merge_gate_rules(
        _pkg(
            browser_verification_evidence=_fresh_evidence(
                verdict="pass", assertions_total=3, assertions_passed=2
            )
        ),
        pol,
        now=_NOW,
    )
    assert ev_assert.gate_decision == "blocked"
    assert ev_assert.gate_reasons == ("browser_verification_failed",)

    # 6. Stale evidence (> 24h) -> needs_you
    stale_ts = (_NOW - timedelta(hours=contract_gates.MAX_BROWSER_EVIDENCE_AGE_HOURS + 1)).isoformat()
    ev_stale = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=_fresh_evidence(verified_at=stale_ts)),
        pol,
        now=_NOW,
    )
    assert ev_stale.gate_decision == "needs_you"
    assert ev_stale.gate_reasons == ("browser_verification_stale",)

    # 7. Fresh passing evidence -> allowed
    ev_ok = contract_gates.evaluate_merge_gate_rules(
        _pkg(browser_verification_evidence=_fresh_evidence()),
        pol,
        now=_NOW,
    )
    assert ev_ok.gate_decision == "allowed"
    assert ev_ok.allowed is True


def test_browser_gate_empty_paths_applies_repo_wide() -> None:
    pol = _policy("direct", require_browser_verification=True, browser_verification_paths=[])
    ev = contract_gates.evaluate_merge_gate_rules(
        _pkg(changed_paths=["looper/cli.py"], browser_verification_evidence=None),
        pol,
        now=_NOW,
    )
    assert ev.gate_decision == "blocked"
    assert ev.gate_reasons == ("browser_verification_missing",)


# --- Acceptance evidence hook (default-off guard) ---


def test_acceptance_evidence_default_off_returns_none_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_embedded", False)
    res = asyncio.run(
        acceptance_evidence.collect_browser_verification_summary(
            task_id="task-1", worktree_key="wt-1"
        )
    )
    assert res is None

    formatted = acceptance_evidence.format_browser_verification_evidence(_fresh_evidence())
    assert "browser_verification: PASS" in formatted
    assert "console_errors=0" in formatted
    assert "network_5xx=0" in formatted
    assert "assertions=2/2" in formatted


# --- CLI verify extensions & v1 verify_get contract ---


def test_cli_verify_assert_text_and_attach_package() -> None:
    parser = cli.build_parser()
    ns = parser.parse_args([
        "browser",
        "verify",
        "ebt_1234567890ab",
        "--url",
        "http://127.0.0.1:3000/checkout",
        "--assert-text",
        "Order Total",
        "--assert-text",
        "Pay Now",
        "--attach-package",
        "cpkg_0123456789ab",
    ])
    path, payload = cli_commands.build_request_from_args(ns)
    assert path == "/api/v1/browser/verify_run"
    assert payload["assertions"] == [
        {"kind": "text_present", "value": "Order Total"},
        {"kind": "text_present", "value": "Pay Now"},
    ]
    assert payload["attach_package_id"] == "cpkg_0123456789ab"


def test_verify_get_endpoint_registered_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_settings, "_enabled", False)
    monkeypatch.setattr(browser_settings, "_embedded", False)
    assert api_v1.find("POST", "/api/v1/browser/verify_get") is None

    monkeypatch.setattr(browser_settings, "_enabled", True)
    monkeypatch.setattr(browser_settings, "_embedded", True)
    op = api_v1.find("POST", "/api/v1/browser/verify_get")
    assert op is not None
    assert op.operation_id == "browser.verify_get"
    assert op.risk == "read"
    assert mobile_auth.is_read_only_allowed(op) is True
