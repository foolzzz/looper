"""Tests for W15-A: smart tiered routing, no-progress advisor escalation, and eval flywheel."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from looper.agents import (
    api_v1,
    eval_flywheel,
    mobile_auth,
    no_progress_advisor,
    smart_routing,
)
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import smart_routing_and_eval as domain
from looper.db import profile_registry as db_profiles
from looper.db import system_settings

PROFILE_FAST = "profile-tier-fast"
PROFILE_STANDARD = "profile-tier-standard"
PROFILE_DEEP = "profile-tier-deep"
PROFILE_FALLBACK = "profile-fallback-default"
PROFILE_ADVISOR = "profile-hetero-advisor"


# ---------------------------------------------------------------------------
# 1. Smart Tiered Model Routing (RFC 0001)
# ---------------------------------------------------------------------------


def test_classify_turn_complexity_tiers_and_monotonic_scores() -> None:
    fast_readonly = smart_routing.classify_turn_complexity(
        "Show current worker status",
        is_readonly_query=True,
    )
    assert fast_readonly.tier == "fast"
    assert "readonly_query" in fast_readonly.reasons

    fast_status = smart_routing.classify_turn_complexity("ping health check")
    assert fast_status.tier == "fast"
    assert "status_or_lookup_query" in fast_status.reasons

    # Short coding/mutation ask must not be downgraded to fast.
    standard_mutation = smart_routing.classify_turn_complexity("Fix the status badge label in header.tsx")
    assert standard_mutation.tier == "standard"

    standard_multi = smart_routing.classify_turn_complexity(
        "Update the serialization helper and add a unit test for empty payloads.",
        file_count=2,
    )
    assert standard_multi.tier == "standard"

    deep_trace = smart_routing.classify_turn_complexity(
        'Traceback (most recent call last):\n  File "app.py", line 42, in run\nRuntimeError: boom'
    )
    assert deep_trace.tier == "deep"
    assert "stack_trace_or_crash_signal" in deep_trace.reasons

    deep_panic = smart_routing.classify_turn_complexity("worker crashed with SIGSEGV panic: nil pointer")
    assert deep_panic.tier == "deep"

    deep_flag = smart_routing.classify_turn_complexity("Check this", has_stack_trace=True)
    assert deep_flag.tier == "deep"

    deep_prior = smart_routing.classify_turn_complexity("Retry the failing test", prior_failures=1)
    assert deep_prior.tier == "deep"
    assert "prior_failures:1" in deep_prior.reasons

    deep_files = smart_routing.classify_turn_complexity("Touch handlers", file_count=4)
    assert deep_files.tier == "deep"
    assert "multi_file_scope:4" in deep_files.reasons

    deep_keywords = smart_routing.classify_turn_complexity(
        "Please refactor the session locking to eliminate the concurrency race condition."
    )
    assert deep_keywords.tier == "deep"
    assert "deep_domain_keywords" in deep_keywords.reasons

    long_spec = ("Paragraph describing system requirements and invariants.\n\n" * 20).strip()
    assert len(long_spec) >= 800
    deep_long = smart_routing.classify_turn_complexity(long_spec)
    assert deep_long.tier == "deep"
    assert any(r.startswith("long_specification:") for r in deep_long.reasons)

    assert fast_readonly.score < standard_mutation.score < deep_trace.score


def test_classify_turn_complexity_rejects_invalid_inputs() -> None:
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.classify_turn_complexity("ok", file_count=-1)
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.classify_turn_complexity("ok", prior_failures=-2)
    with pytest.raises(smart_routing.SmartRoutingError):
        smart_routing.classify_turn_complexity("ok", file_count=True)  # type: ignore[arg-type]


def test_resolve_routed_profile_disabled_default_and_graceful_fallbacks() -> None:
    default_cfg = smart_routing.SmartRoutingConfig()
    assert default_cfg.enabled is False

    deep_decision = smart_routing.classify_turn_complexity("root-cause analysis for deadlock")
    fast_decision = smart_routing.classify_turn_complexity("status", is_readonly_query=True)
    std_decision = smart_routing.classify_turn_complexity("Update helper docstring and return format.")

    # Disabled default: always passes through fallback unchanged.
    disabled_res = smart_routing.resolve_routed_profile(
        default_cfg,
        deep_decision,
        fallback_profile_id=PROFILE_FALLBACK,
    )
    assert disabled_res == {
        "routed": False,
        "tier": "deep",
        "profile_id": PROFILE_FALLBACK,
        "reason": "disabled",
    }

    # Enabled with all tiers configured.
    full_cfg = smart_routing.SmartRoutingConfig(
        enabled=True,
        fast_profile_id=PROFILE_FAST,
        standard_profile_id=PROFILE_STANDARD,
        deep_profile_id=PROFILE_DEEP,
    )
    assert smart_routing.resolve_routed_profile(full_cfg, fast_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": True,
        "tier": "fast",
        "profile_id": PROFILE_FAST,
        "reason": "tier_match:fast",
    }
    assert smart_routing.resolve_routed_profile(full_cfg, std_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": True,
        "tier": "standard",
        "profile_id": PROFILE_STANDARD,
        "reason": "tier_match:standard",
    }
    assert smart_routing.resolve_routed_profile(full_cfg, deep_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": True,
        "tier": "deep",
        "profile_id": PROFILE_DEEP,
        "reason": "tier_match:deep",
    }

    # Graceful fallbacks: deep -> standard, fast -> standard.
    std_only = smart_routing.SmartRoutingConfig(enabled=True, standard_profile_id=PROFILE_STANDARD)
    assert smart_routing.resolve_routed_profile(std_only, deep_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": True,
        "tier": "deep",
        "profile_id": PROFILE_STANDARD,
        "reason": "fallback_to_standard",
    }
    assert smart_routing.resolve_routed_profile(std_only, fast_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": True,
        "tier": "fast",
        "profile_id": PROFILE_STANDARD,
        "reason": "fallback_to_standard",
    }

    # Enabled with zero configured tier profiles: falls back explicitly, never hardcodes a model name.
    empty_enabled = smart_routing.SmartRoutingConfig(enabled=True)
    assert smart_routing.resolve_routed_profile(empty_enabled, deep_decision, fallback_profile_id=PROFILE_FALLBACK) == {
        "routed": False,
        "tier": "deep",
        "profile_id": PROFILE_FALLBACK,
        "reason": "fallback_unconfigured",
    }


def test_smart_routing_persistence_and_profile_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        for k, v in values.items():
            if v is None:
                store.pop(k, None)
            else:
                store[k] = v

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(
        db_profiles,
        "list_profiles",
        AsyncMock(return_value=[{"id": PROFILE_FAST}, {"id": PROFILE_STANDARD}, {"id": PROFILE_DEEP}]),
    )

    async def scenario() -> None:
        # Unset defaults to disabled.
        initial = await smart_routing.get_config()
        assert initial == smart_routing.SmartRoutingConfig()

        # Unknown profile rejected without persisting.
        with pytest.raises(smart_routing.UnknownProfileError) as exc_info:
            await smart_routing.update_config(enabled=True, deep_profile_id="nonexistent-profile")
        assert exc_info.value.missing_profile_ids == ("nonexistent-profile",)
        assert smart_routing.SETTING_KEY not in store

        # Valid profiles saved and round-tripped.
        saved = await smart_routing.update_config(
            enabled=True,
            fast_profile_id=PROFILE_FAST,
            standard_profile_id=PROFILE_STANDARD,
            deep_profile_id=PROFILE_DEEP,
        )
        assert saved.enabled is True
        assert saved.deep_profile_id == PROFILE_DEEP
        assert await smart_routing.get_config() == saved

        # Partial update clears a single tier and preserves others.
        cleared = await smart_routing.update_config(fast_profile_id=None)
        assert cleared.enabled is True
        assert cleared.fast_profile_id is None
        assert cleared.standard_profile_id == PROFILE_STANDARD
        assert cleared.deep_profile_id == PROFILE_DEEP

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Deterministic No-Progress Advisor Escalation
# ---------------------------------------------------------------------------


def test_error_signature_normalizes_volatile_tokens() -> None:
    err1 = (
        "\x1b[31m2026-12-16T10:01:02.123Z ERROR\x1b[0m at /tmp/run-aaa/worker.py:42:10 "
        "pid=1234 obj=0x7ffee1234abc AssertionError: expected 1 (line 42)"
    )
    err2 = (
        "2026-12-16T10:09:55.987Z ERROR at /private/tmp/run-bbb/worker.py:99:3 "
        "pid=9999 obj=0x7ffee9876def AssertionError: expected 1 (line 99)"
    )
    sig1 = no_progress_advisor.normalize_error_signature(err1)
    sig2 = no_progress_advisor.normalize_error_signature(err2)
    assert len(sig1) == 16
    assert sig1 == sig2
    assert no_progress_advisor.normalize_error_signature("   ") == ""


def test_no_progress_trips_on_repeated_error_signature_and_resets_after_pass() -> None:
    tracker = no_progress_advisor.NoProgressTracker(repeat_threshold=2, max_empty_diffs=2)

    v1 = tracker.record(
        no_progress_advisor.AttemptFingerprint(
            attempt_no=1,
            passed=False,
            error_text="2026-12-16T10:00:01Z KeyError: 'token' at /tmp/a/x.py:12",
            diff_text="+ a = 1",
        )
    )
    assert v1.tripped is False

    v2 = tracker.record(
        no_progress_advisor.AttemptFingerprint(
            attempt_no=2,
            passed=False,
            error_text="2026-12-16T10:02:05Z KeyError: 'token' at /tmp/b/x.py:88",
            diff_text="+ a = 2",
        )
    )
    assert v2.tripped is True
    assert v2.reason == "repeated_error_signature"
    assert v2.consecutive_count == 2
    assert len(v2.error_signature) == 16

    # A passing attempt clears the consecutive failure streak.
    v3 = tracker.record(no_progress_advisor.AttemptFingerprint(attempt_no=3, passed=True, diff_text="+ a = 3"))
    assert v3.tripped is False
    assert v3.reason == "none"

    # A single failure after passing must not re-trip.
    v4 = tracker.record(
        no_progress_advisor.AttemptFingerprint(
            attempt_no=4,
            passed=False,
            error_text="2026-12-16T10:05:05Z KeyError: 'token' at /tmp/c/x.py:90",
            diff_text="+ a = 4",
        )
    )
    assert v4.tripped is False


def test_no_progress_trips_on_repeated_empty_or_identical_diffs() -> None:
    # Consecutive empty diffs with different errors -> repeated_empty_diff.
    verdict_empty = no_progress_advisor.evaluate_no_progress(
        [
            {"attempt_no": 1, "passed": False, "error_text": "lint failure alpha", "diff_text": ""},
            {"attempt_no": 2, "passed": False, "error_text": "typecheck failure beta", "diff_text": "   "},
        ],
        repeat_threshold=2,
        max_empty_diffs=2,
    )
    assert verdict_empty.tripped is True
    assert verdict_empty.reason == "repeated_empty_diff"
    assert verdict_empty.consecutive_count == 2
    assert verdict_empty.diff_signature == ""

    # Consecutive identical non-empty diffs (ignoring git index header) -> repeated_empty_diff.
    verdict_same = no_progress_advisor.evaluate_no_progress(
        [
            {
                "attempt_no": 1,
                "passed": False,
                "error_text": "test_one failed",
                "diff_text": "index 1111111..2222222 100644\n+return 42\n",
            },
            {
                "attempt_no": 2,
                "passed": False,
                "error_text": "test_two failed",
                "diff_text": "index 3333333..4444444 100644\n+return 42\n",
            },
        ],
        repeat_threshold=2,
        max_empty_diffs=2,
    )
    assert verdict_same.tripped is True
    assert verdict_same.reason == "repeated_empty_diff"
    assert len(verdict_same.diff_signature) == 16


def test_advisor_consult_brief_redacts_secrets_and_local_paths() -> None:
    attempts = [
        no_progress_advisor.AttemptFingerprint(
            attempt_no=1,
            passed=False,
            error_text=(
                "Auth failed with Authorization: Bearer super_secret_token_12345 "
                "and api_key=sk-live-secretvalue987654321 at /Users/alice/work/secret_app.py:44"
            ),
            summary="Tried calling gateway with token=ghp_abcdef1234567890",
        ),
        no_progress_advisor.AttemptFingerprint(
            attempt_no=2,
            passed=False,
            error_text=(
                "Auth failed with Authorization: Bearer super_secret_token_12345 "
                "and api_key=sk-live-secretvalue987654321 at /Users/alice/work/secret_app.py:55"
            ),
            summary="Retried same call",
        ),
    ]
    verdict = no_progress_advisor.evaluate_no_progress(attempts)
    assert verdict.tripped is True

    brief = no_progress_advisor.build_advisor_consult_brief(
        "Fix auth refresh using password=my_top_secret_pw in /Users/alice/repo",
        attempts,
        verdict,
        advisor_profile_id=PROFILE_ADVISOR,
    )
    assert brief["read_only"] is True
    assert brief["advisor_profile_id"] == PROFILE_ADVISOR
    serialized = str(brief)
    for leaked in (
        "super_secret_token_12345",
        "sk-live-secretvalue987654321",
        "ghp_abcdef1234567890",
        "my_top_secret_pw",
        "/Users/alice",
    ):
        assert leaked not in serialized
    assert "[redacted]" in brief["prompt_packet"]
    assert "<local-home>" in brief["prompt_packet"]


# ---------------------------------------------------------------------------
# 3. 1-Click Failure-to-Eval Regression Flywheel
# ---------------------------------------------------------------------------


def test_eval_flywheel_capture_redaction_permissions_list_and_smoke(tmp_path: Path) -> None:
    async def scenario() -> None:
        captured = await eval_flywheel.capture_case(
            tmp_path,
            case_id="rollback-guard-01",
            title="Require rollback steps for /Users/alice/repo migration",
            source_kind="correction",
            source_ref="turn:123 api_key=sk-live-abc1234567890",
            prompt_excerpt=(
                "Deploy failed with Bearer top_secret_bearer_token_999 in "
                "/Users/alice/private/deploy.py and /tmp/scratch-42/out.log"
            ),
            expected_patterns=["rollback plan", r"status:\s+verified", "re:exit_code=(0|2)"],
            forbidden_patterns=["force push", "skip tests", "[redacted]"],
            target_playbook_slug="deploy-safe",
        )
        assert captured.case_id == "rollback-guard-01"

        case_file = tmp_path / ".local" / "eval_flywheel" / "rollback-guard-01.json"
        assert case_file.is_file()
        assert stat.S_IMODE(os.stat(case_file).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(case_file.parent).st_mode) == 0o700

        raw_disk = case_file.read_text(encoding="utf-8")
        for leaked in (
            "sk-live-abc1234567890",
            "top_secret_bearer_token_999",
            "/Users/alice",
            "/tmp/scratch-42",
        ):
            assert leaked not in raw_disk
        assert "<local-path>" in raw_disk

        # Capture a second case targeting a different playbook.
        await eval_flywheel.capture_case(
            tmp_path,
            case_id="incident-check-02",
            title="Incident must include blast radius",
            source_kind="incident",
            prompt_excerpt="Summarize outage impact.",
            expected_patterns=["blast radius"],
            forbidden_patterns=["unverified guess"],
            target_playbook_slug="oncall-triage",
        )

        listed = await eval_flywheel.list_cases(tmp_path, limit=10)
        assert len(listed) == 2
        assert {c.case_id for c in listed} == {"rollback-guard-01", "incident-check-02"}

        # Passing smoke run (resolves by target_playbook_slug and case_id).
        pass_report = await eval_flywheel.run_smoke_suite(
            tmp_path,
            candidate_texts={
                "deploy-safe": "Includes rollback plan; status: verified; exit_code=0.",
                "incident-check-02": "Measured blast radius is 2% of traffic.",
            },
        )
        assert pass_report["total"] == 2
        assert pass_report["passed"] == 2
        assert pass_report["failed"] == 0
        assert pass_report["pass_rate"] == 1.0

        # Regression failure smoke run (missing expected + matched forbidden).
        fail_report = await eval_flywheel.run_smoke_suite(
            tmp_path,
            candidate_texts={
                "rollback-guard-01": "We can force push directly without checks.",
            },
            case_ids=["rollback-guard-01"],
        )
        assert fail_report["total"] == 1
        assert fail_report["passed"] == 0
        assert fail_report["failed"] == 1
        assert fail_report["pass_rate"] == 0.0
        row = fail_report["results"][0]
        assert row["passed"] is False
        assert row["matched_forbidden"] == ["force push"]
        assert set(row["missing_expected"]) == {"rollback plan", r"status:\s+verified", "re:exit_code=(0|2)"}

        # Unknown case_id fails fast.
        with pytest.raises(eval_flywheel.CaseNotFoundError):
            await eval_flywheel.run_smoke_suite(
                tmp_path,
                candidate_texts={"default": "ok"},
                case_ids=["does-not-exist"],
            )

    asyncio.run(scenario())


def test_eval_flywheel_rejects_traversal_bad_regex_and_symlink_dir(tmp_path: Path) -> None:
    async def scenario() -> None:
        with pytest.raises(eval_flywheel.EvalFlywheelError):
            await eval_flywheel.capture_case(
                tmp_path,
                case_id="../escape",
                title="Bad ID",
                source_kind="correction",
                prompt_excerpt="test",
                expected_patterns=["ok"],
            )

        with pytest.raises(eval_flywheel.EvalFlywheelError):
            await eval_flywheel.capture_case(
                tmp_path,
                case_id="bad-regex",
                title="Bad Regex",
                source_kind="correction",
                prompt_excerpt="test",
                expected_patterns=["re:[unclosed"],
            )

        # Refuse symlinked eval_flywheel directory.
        outside = tmp_path / "outside"
        outside.mkdir()
        local_dir = tmp_path / ".local"
        local_dir.mkdir()
        (local_dir / "eval_flywheel").symlink_to(outside)
        with pytest.raises(eval_flywheel.EvalFlywheelError, match="symlink"):
            await eval_flywheel.capture_case(
                tmp_path,
                case_id="symlink-attempt",
                title="Symlink test",
                source_kind="task_rework",
                prompt_excerpt="test",
                expected_patterns=["ok"],
            )

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Full v1 API Domain Dispatch & Invariants
# ---------------------------------------------------------------------------


def test_v1_domain_operations_mobile_auth_and_end_to_end_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    expected_ops = {
        "smart_routing.get": "read",
        "smart_routing.update": "write",
        "smart_routing.preview": "read",
        "no_progress.evaluate": "read",
        "eval_flywheel.capture": "write",
        "eval_flywheel.list": "read",
        "eval_flywheel.run_smoke": "read",
    }
    op_by_id = {op.operation_id: op for op in api_v1.operations() if op.operation_id in expected_ops}
    assert set(op_by_id) == set(expected_ops)

    for op_id, expected_risk in expected_ops.items():
        op = op_by_id[op_id]
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE
        assert op.risk == expected_risk
        assert op.description.startswith(op.summary.rstrip("…"))
        assert mobile_auth.is_read_only_allowed(op) is (expected_risk == "read")

    store: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        for k, v in values.items():
            if v is None:
                store.pop(k, None)
            else:
                store[k] = v

    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(
        db_profiles,
        "list_profiles",
        AsyncMock(return_value=[{"id": PROFILE_FAST}, {"id": PROFILE_STANDARD}, {"id": PROFILE_DEEP}]),
    )

    fake_server = SimpleNamespace(_runtime_root=tmp_path)

    async def run_handlers() -> None:
        # 1. smart_routing.get default (disabled)
        cfg = await domain.run(fake_server, op_by_id["smart_routing.get"], {}, api_v1.OPERATOR, {})
        assert cfg == smart_routing.SmartRoutingConfig().to_dict()
        assert cfg["enabled"] is False
        assert cfg["rollout_percent"] == 0
        assert cfg["fast_profile_id"] is None
        assert cfg["standard_profile_id"] is None
        assert cfg["deep_profile_id"] is None
        api_v1.validate_arguments(op_by_id["smart_routing.get"].result, cfg)

        # 2. smart_routing.update rejects empty payload & unknown profile
        with pytest.raises(PublicOpError) as empty_err:
            await domain.run(fake_server, op_by_id["smart_routing.update"], {}, api_v1.OPERATOR, {})
        assert empty_err.value.code is ErrorCode.INVALID

        with pytest.raises(PublicOpError) as bad_prof:
            await domain.run(
                fake_server,
                op_by_id["smart_routing.update"],
                {"enabled": True, "deep_profile_id": "unknown-prof"},
                api_v1.OPERATOR,
                {},
            )
        assert bad_prof.value.code is ErrorCode.INVALID

        # 3. smart_routing.update succeeds & preview routes deep turn
        updated = await domain.run(
            fake_server,
            op_by_id["smart_routing.update"],
            {
                "enabled": True,
                "rollout_percent": 100,
                "fast_profile_id": PROFILE_FAST,
                "standard_profile_id": PROFILE_STANDARD,
                "deep_profile_id": PROFILE_DEEP,
            },
            api_v1.OPERATOR,
            {},
        )
        assert updated["enabled"] is True
        api_v1.validate_arguments(op_by_id["smart_routing.update"].result, updated)

        preview = await domain.run(
            fake_server,
            op_by_id["smart_routing.preview"],
            {
                "text": "Investigate root-cause of concurrency deadlock across services",
                "file_count": 5,
                "fallback_profile_id": PROFILE_FALLBACK,
            },
            api_v1.OPERATOR,
            {},
        )
        assert preview["decision"]["tier"] == "deep"
        assert preview["resolution"]["routed"] is True
        assert preview["resolution"]["profile_id"] == PROFILE_DEEP
        api_v1.validate_arguments(op_by_id["smart_routing.preview"].result, preview)

        # 4. no_progress.evaluate: not tripped -> advisor_brief is None
        ok_eval = await domain.run(
            fake_server,
            op_by_id["no_progress.evaluate"],
            {
                "task_goal": "Fix build",
                "attempts": [{"attempt_no": 1, "passed": True, "diff_text": "+ok"}],
                "advisor_profile_id": PROFILE_ADVISOR,
            },
            api_v1.OPERATOR,
            {},
        )
        assert ok_eval["verdict"]["tripped"] is False
        assert ok_eval["advisor_brief"] is None
        api_v1.validate_arguments(op_by_id["no_progress.evaluate"].result, ok_eval)

        # 5. no_progress.evaluate: tripped -> returns redacted brief
        tripped_eval = await domain.run(
            fake_server,
            op_by_id["no_progress.evaluate"],
            {
                "task_goal": "Fix auth using api_key=sk-test-1234567890",
                "advisor_profile_id": PROFILE_ADVISOR,
                "attempts": [
                    {"attempt_no": 1, "passed": False, "error_text": "Timeout at 10:01:02 line 10"},
                    {"attempt_no": 2, "passed": False, "error_text": "Timeout at 10:03:04 line 20"},
                ],
            },
            api_v1.OPERATOR,
            {},
        )
        assert tripped_eval["verdict"]["tripped"] is True
        assert tripped_eval["verdict"]["reason"] == "repeated_error_signature"
        assert tripped_eval["advisor_brief"] is not None
        assert tripped_eval["advisor_brief"]["read_only"] is True
        assert "sk-test-1234567890" not in tripped_eval["advisor_brief"]["prompt_packet"]
        api_v1.validate_arguments(op_by_id["no_progress.evaluate"].result, tripped_eval)

        # 6. eval_flywheel.capture / list / run_smoke
        captured = await domain.run(
            fake_server,
            op_by_id["eval_flywheel.capture"],
            {
                "case_id": "v1-smoke-01",
                "title": "Ensure migration mentions dry run",
                "source_kind": "task_rework",
                "prompt_excerpt": "Run schema migration safely.",
                "expected_patterns": ["dry_run"],
                "forbidden_patterns": ["DROP TABLE"],
                "target_playbook_slug": "db-migrate",
            },
            api_v1.OPERATOR,
            {},
        )
        assert captured["case"]["case_id"] == "v1-smoke-01"
        api_v1.validate_arguments(op_by_id["eval_flywheel.capture"].result, captured)

        listed = await domain.run(fake_server, op_by_id["eval_flywheel.list"], {"limit": 10}, api_v1.OPERATOR, {})
        assert listed["total"] == 1
        api_v1.validate_arguments(op_by_id["eval_flywheel.list"].result, listed)

        smoke = await domain.run(
            fake_server,
            op_by_id["eval_flywheel.run_smoke"],
            {"candidate_texts": {"db-migrate": "Step 1: run with dry_run=true."}},
            api_v1.OPERATOR,
            {},
        )
        assert smoke["total"] == 1
        assert smoke["passed"] == 1
        assert smoke["pass_rate"] == 1.0
        api_v1.validate_arguments(op_by_id["eval_flywheel.run_smoke"].result, smoke)

        # Missing runtime_root returns UNAVAILABLE.
        with pytest.raises(PublicOpError) as no_root:
            await domain.run(None, op_by_id["eval_flywheel.list"], {}, api_v1.OPERATOR, {})
        assert no_root.value.code is ErrorCode.UNAVAILABLE

        # Missing case_id returns NOT_FOUND.
        with pytest.raises(PublicOpError) as missing_case:
            await domain.run(
                fake_server,
                op_by_id["eval_flywheel.run_smoke"],
                {"candidate_texts": {"default": "ok"}, "case_ids": ["unknown-case"]},
                api_v1.OPERATOR,
                {},
            )
        assert missing_case.value.code is ErrorCode.NOT_FOUND

    asyncio.run(run_handlers())
