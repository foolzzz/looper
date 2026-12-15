"""Tests for native multi-profile cross-review engine and /api/v1/cross_review/* domain."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from looper.agents import api_v1, cross_review, mobile_auth
from looper.agents.action_levels import ActionLevel
from looper.agents.ops import ErrorCode, PublicOpError
from looper.agents.v1_domains import cross_review as cross_review_domain
from looper.db import profile_registry as db_profiles
from looper.db import system_settings

PROFILE_A = "profile-reviewer-alpha"
PROFILE_B = "profile-reviewer-beta"
PROFILE_C = "profile-reviewer-gamma"
PROFILE_D = "profile-reviewer-delta"
PROFILE_ARBITER = "profile-arbiter-omega"


def _finding(
    reviewer: str,
    *,
    path: str = "looper/agents/example.py",
    line_start: int = 10,
    line_end: int = 12,
    severity: str = "blocking",
    category: str = "correctness",
    summary: str = "Potential null dereference",
    suggestion: str = "Guard against None before dereferencing.",
) -> dict:
    return {
        "reviewer_profile_id": reviewer,
        "path": path,
        "line_start": line_start,
        "line_end": line_end,
        "severity": severity,
        "category": category,
        "summary": summary,
        "suggestion": suggestion,
    }


def test_deduplicate_merges_normalized_paths_and_overlapping_lines_within_3() -> None:
    findings = [
        _finding(
            PROFILE_A,
            path="./src/service.py",
            line_start=10,
            line_end=12,
            severity="advisory",
            category="Security",
            summary="Missing auth check on handler",
            suggestion="Validate operator token.",
        ),
        _finding(
            PROFILE_B,
            path="src\\service.py",
            line_start=15,
            line_end=16,
            severity="blocking",
            category="security",
            summary="Unauthenticated endpoint allows write",
            suggestion="Require operator principal.",
        ),
        # Gap of 4 lines (20 - 16 = 4 > 3): must stay separate.
        _finding(
            PROFILE_B,
            path="/src//service.py",
            line_start=20,
            line_end=22,
            severity="nit",
            category="security",
            summary="Separate security note further down",
        ),
        # Same line range, different category: must stay separate.
        _finding(
            PROFILE_A,
            path="src/service.py",
            line_start=10,
            line_end=12,
            severity="advisory",
            category="performance",
            summary="Unbounded query inside loop",
        ),
    ]

    result = cross_review.deduplicate_and_synthesize(
        findings,
        head_sha="a1b2c3d4e5f6",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        min_blocking_consensus=2,
    )

    assert result.verdict is cross_review.ReviewVerdict.CHANGES_REQUESTED
    assert result.head_sha == "a1b2c3d4e5f6"
    assert result.blocking_count == 1
    assert result.qualifying_blocking_count == 1
    assert result.disputed_blocking_count == 0
    assert result.advisory_count == 1
    assert result.nit_count == 1
    assert len(result.findings) == 3

    merged = result.findings[0]
    assert merged.path == "src/service.py"
    assert merged.line_start == 10
    assert merged.line_end == 16
    assert merged.severity is cross_review.ReviewSeverity.BLOCKING
    assert merged.category == "security"
    assert merged.consensus_count == 2
    assert merged.total_reviewers == 2
    assert merged.consensus_tier is cross_review.ConsensusTier.UNANIMOUS
    assert merged.supporting_profiles == (PROFILE_A, PROFILE_B)
    assert merged.merged_count == 2
    assert merged.qualifies_blocking is True

    # Input order invariance: reversed order produces identical synthesis and fingerprint.
    reversed_result = cross_review.deduplicate_and_synthesize(
        list(reversed(findings)),
        head_sha="a1b2c3d4e5f6",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        min_blocking_consensus=2,
    )
    assert reversed_result.to_dict() == result.to_dict()


def test_same_reviewer_duplicate_findings_never_inflate_consensus() -> None:
    findings = [
        _finding(PROFILE_A, line_start=40, line_end=41, severity="blocking", summary="First note"),
        _finding(PROFILE_A, line_start=42, line_end=43, severity="blocking", summary="Second note"),
    ]
    result = cross_review.deduplicate_and_synthesize(
        findings,
        head_sha="deadbeef1234",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        min_blocking_consensus=2,
        arbiter_profile_id=PROFILE_ARBITER,
    )

    assert len(result.findings) == 1
    item = result.findings[0]
    assert item.consensus_count == 1
    assert item.merged_count == 2
    assert item.consensus_tier is cross_review.ConsensusTier.SINGLE
    assert item.supporting_profiles == (PROFILE_A,)
    assert item.qualifies_blocking is False
    assert result.verdict is cross_review.ReviewVerdict.NEEDS_HUMAN
    assert result.needs_arbiter is True


def test_verdict_transitions_approved_changes_requested_and_needs_human() -> None:
    # 1. Advisory + nit only -> approved.
    approved = cross_review.deduplicate_and_synthesize(
        [
            _finding(PROFILE_A, severity="advisory", summary="Consider extracting helper"),
            _finding(PROFILE_B, severity="nit", line_start=50, line_end=50, summary="Rename local"),
        ],
        head_sha="11112222",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B, PROFILE_C],
        min_blocking_consensus=2,
    )
    assert approved.verdict is cross_review.ReviewVerdict.APPROVED
    assert approved.blocking_count == 0
    assert approved.advisory_count == 1
    assert approved.nit_count == 1

    # 2. Single-reviewer blocking under consensus >= 2 -> needs_human.
    disputed = cross_review.deduplicate_and_synthesize(
        [_finding(PROFILE_A, severity="blocking", summary="Race condition")],
        head_sha="11112222",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B, PROFILE_C],
        min_blocking_consensus=2,
    )
    assert disputed.verdict is cross_review.ReviewVerdict.NEEDS_HUMAN
    assert disputed.disputed_blocking_count == 1
    assert disputed.qualifying_blocking_count == 0
    assert disputed.needs_arbiter is False

    # 3. 2 of 3 reviewers agree on blocking -> majority tier + changes_requested.
    majority = cross_review.deduplicate_and_synthesize(
        [
            _finding(PROFILE_A, line_start=100, line_end=102, severity="blocking"),
            _finding(PROFILE_C, line_start=103, line_end=105, severity="blocking"),
        ],
        head_sha="11112222",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B, PROFILE_C],
        min_blocking_consensus=2,
    )
    assert majority.verdict is cross_review.ReviewVerdict.CHANGES_REQUESTED
    assert majority.findings[0].consensus_count == 2
    assert majority.findings[0].consensus_tier is cross_review.ConsensusTier.MAJORITY
    assert majority.findings[0].supporting_profiles == (PROFILE_A, PROFILE_C)

    # 4. Single-reviewer blocking under min_blocking_consensus=1 -> changes_requested.
    strict_single = cross_review.deduplicate_and_synthesize(
        [_finding(PROFILE_B, severity="blocking")],
        head_sha="11112222",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        min_blocking_consensus=1,
    )
    assert strict_single.verdict is cross_review.ReviewVerdict.CHANGES_REQUESTED
    assert strict_single.qualifying_blocking_count == 1


def test_head_sha_binding_and_fingerprint_guard() -> None:
    findings = [_finding(PROFILE_A, severity="advisory")]
    res_a = cross_review.deduplicate_and_synthesize(
        findings,
        head_sha="aaaa1111",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
    )
    res_b = cross_review.deduplicate_and_synthesize(
        findings,
        head_sha="bbbb2222",
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
    )
    assert res_a.fingerprint != res_b.fingerprint
    assert res_a.findings[0].finding_id != res_b.findings[0].finding_id

    with pytest.raises(cross_review.HeadShaDriftError):
        cross_review.deduplicate_and_synthesize(
            findings,
            head_sha="bbbb2222",
            expected_head_sha="aaaa1111",
            require_head_sha_match=True,
            reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        )

    # Disabling head_sha check permits evaluation across differing SHAs.
    relaxed = cross_review.deduplicate_and_synthesize(
        findings,
        head_sha="bbbb2222",
        expected_head_sha="aaaa1111",
        require_head_sha_match=False,
        reviewer_profile_ids=[PROFILE_A, PROFILE_B],
    )
    assert relaxed.head_sha == "bbbb2222"


def test_validation_rejects_bad_paths_unknown_reviewers_and_invalid_presets() -> None:
    with pytest.raises(cross_review.CrossReviewError, match="invalid finding path"):
        cross_review.ReviewFinding.from_mapping(_finding(PROFILE_A, path="../etc/passwd"))

    with pytest.raises(cross_review.CrossReviewError, match="not in reviewer_profile_ids"):
        cross_review.deduplicate_and_synthesize(
            [_finding(PROFILE_C)],
            head_sha="abcd1234",
            reviewer_profile_ids=[PROFILE_A, PROFILE_B],
        )

    with pytest.raises(cross_review.CrossReviewError, match="2 to 4"):
        cross_review.CrossReviewPreset(
            id="too-few",
            name="Too Few",
            reviewer_profile_ids=(PROFILE_A,),
        )

    with pytest.raises(cross_review.CrossReviewError, match="2 to 4"):
        cross_review.CrossReviewPreset(
            id="too-many",
            name="Too Many",
            reviewer_profile_ids=(PROFILE_A, PROFILE_B, PROFILE_C, PROFILE_D, PROFILE_ARBITER),
        )

    with pytest.raises(cross_review.CrossReviewError, match="duplicate reviewer"):
        cross_review.CrossReviewPreset(
            id="dup",
            name="Dup",
            reviewer_profile_ids=(PROFILE_A, PROFILE_A),
        )

    with pytest.raises(cross_review.CrossReviewError, match="min_blocking_consensus"):
        cross_review.CrossReviewPreset(
            id="bad-threshold",
            name="Bad Threshold",
            reviewer_profile_ids=(PROFILE_A, PROFILE_B),
            min_blocking_consensus=3,
        )


def test_settings_backed_preset_crud_and_profile_validation(monkeypatch) -> None:
    store: dict[str, str] = {}

    async def fake_get_settings(keys, *, pool=None):
        return {k: store[k] for k in keys if k in store}

    async def fake_put_settings(values, *, pool=None):
        for k, v in values.items():
            if v is None:
                store.pop(k, None)
            else:
                store[k] = v

    configured_profiles = [
        {"id": PROFILE_A, "name": "Alpha"},
        {"id": PROFILE_B, "name": "Beta"},
        {"id": PROFILE_C, "name": "Gamma"},
        {"id": PROFILE_ARBITER, "name": "Omega Arbiter"},
    ]
    monkeypatch.setattr(system_settings, "get_settings", fake_get_settings)
    monkeypatch.setattr(system_settings, "put_settings", fake_put_settings)
    monkeypatch.setattr(db_profiles, "list_profiles", AsyncMock(return_value=configured_profiles))

    async def scenario() -> None:
        assert await cross_review.list_presets() == []

        # Unknown reviewer profile rejected.
        with pytest.raises(cross_review.UnknownProfileError) as exc_info:
            await cross_review.save_preset(
                {
                    "id": "invalid-reviewer",
                    "name": "Invalid",
                    "reviewer_profile_ids": [PROFILE_A, "profile-missing"],
                }
            )
        assert exc_info.value.missing_profile_ids == ("profile-missing",)

        # Unknown arbiter profile rejected.
        with pytest.raises(cross_review.UnknownProfileError) as exc_arb:
            await cross_review.save_preset(
                {
                    "id": "invalid-arbiter",
                    "name": "Invalid Arbiter",
                    "reviewer_profile_ids": [PROFILE_A, PROFILE_B],
                    "arbiter_profile_id": "profile-unknown-arbiter",
                }
            )
        assert exc_arb.value.missing_profile_ids == ("profile-unknown-arbiter",)

        # Save valid preset.
        saved = await cross_review.save_preset(
            {
                "id": "dual-strict",
                "name": "Dual Strict Review",
                "reviewer_profile_ids": [PROFILE_A, PROFILE_B],
                "arbiter_profile_id": PROFILE_ARBITER,
                "min_blocking_consensus": 2,
                "require_head_sha_match": True,
            }
        )
        assert saved.id == "dual-strict"
        assert saved.reviewer_profile_ids == (PROFILE_A, PROFILE_B)
        assert saved.arbiter_profile_id == PROFILE_ARBITER

        listed = await cross_review.list_presets()
        assert len(listed) == 1
        assert listed[0] == saved

        # Duplicate name on another ID rejected.
        with pytest.raises(cross_review.PresetConflictError):
            await cross_review.save_preset(
                {
                    "id": "another-id",
                    "name": "dual strict review",
                    "reviewer_profile_ids": [PROFILE_A, PROFILE_C],
                }
            )

        # Upsert same ID updates in place.
        updated = await cross_review.save_preset(
            {
                "id": "dual-strict",
                "name": "Dual Strict Review",
                "reviewer_profile_ids": [PROFILE_A, PROFILE_B, PROFILE_C],
                "arbiter_profile_id": None,
                "min_blocking_consensus": 2,
                "require_head_sha_match": True,
            }
        )
        assert len(await cross_review.list_presets()) == 1
        assert updated.reviewer_profile_ids == (PROFILE_A, PROFILE_B, PROFILE_C)
        assert updated.arbiter_profile_id is None

        # Delete removes preset and clears setting when empty.
        assert await cross_review.delete_preset("dual-strict") is True
        assert await cross_review.delete_preset("dual-strict") is False
        assert await cross_review.list_presets() == []
        assert cross_review.PRESETS_SETTING_KEY not in store

    asyncio.run(scenario())


def test_v1_domain_operations_mobile_auth_and_end_to_end_handlers(monkeypatch) -> None:
    op_ids = {
        "cross_review.presets_list": "read",
        "cross_review.presets_save": "write",
        "cross_review.presets_delete": "write",
        "cross_review.evaluate_findings": "read",
    }
    op_by_id = {op.operation_id: op for op in api_v1.operations() if op.operation_id in op_ids}
    assert set(op_by_id) == set(op_ids)

    for op_id, expected_risk in op_ids.items():
        op = op_by_id[op_id]
        assert op.operator_only is True
        assert op.level is ActionLevel.INSIDE
        assert op.risk == expected_risk
        assert op.description.startswith(op.summary.rstrip("…"))

    # Mobile read_only devices may read/evaluate but cannot mutate presets.
    assert mobile_auth.is_read_only_allowed(op_by_id["cross_review.presets_list"]) is True
    assert mobile_auth.is_read_only_allowed(op_by_id["cross_review.evaluate_findings"]) is True
    assert mobile_auth.is_read_only_allowed(op_by_id["cross_review.presets_save"]) is False
    assert mobile_auth.is_read_only_allowed(op_by_id["cross_review.presets_delete"]) is False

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
        AsyncMock(return_value=[{"id": PROFILE_A}, {"id": PROFILE_B}, {"id": PROFILE_ARBITER}]),
    )

    async def run_handlers() -> None:
        saved = await cross_review_domain.run(
            None,
            op_by_id["cross_review.presets_save"],
            {
                "id": "bench-preset",
                "name": "Workbench Dual",
                "reviewer_profile_ids": [PROFILE_A, PROFILE_B],
                "arbiter_profile_id": PROFILE_ARBITER,
                "min_blocking_consensus": 2,
                "require_head_sha_match": True,
            },
            api_v1.OPERATOR,
            {},
        )
        assert saved["preset"]["id"] == "bench-preset"

        listed = await cross_review_domain.run(
            None,
            op_by_id["cross_review.presets_list"],
            {},
            api_v1.OPERATOR,
            {},
        )
        assert len(listed["presets"]) == 1

        # Evaluate using saved preset_id.
        evaluated = await cross_review_domain.run(
            None,
            op_by_id["cross_review.evaluate_findings"],
            {
                "head_sha": "c0ffee99",
                "expected_head_sha": "c0ffee99",
                "preset_id": "bench-preset",
                "findings": [
                    _finding(PROFILE_A, line_start=12, line_end=14, severity="blocking"),
                    _finding(PROFILE_B, line_start=15, line_end=16, severity="blocking"),
                ],
            },
            api_v1.OPERATOR,
            {},
        )
        assert evaluated["verdict"] == "changes_requested"
        assert evaluated["findings"][0]["consensus_count"] == 2
        assert evaluated["findings"][0]["consensus_tier"] == "unanimous"

        # Mismatched expected_head_sha maps to 409 fingerprint_drifted without changing ErrorDetails.
        with pytest.raises(PublicOpError) as drifted:
            await cross_review_domain.run(
                None,
                op_by_id["cross_review.evaluate_findings"],
                {
                    "head_sha": "c0ffee99",
                    "expected_head_sha": "deadbeef",
                    "preset_id": "bench-preset",
                    "findings": [],
                },
                api_v1.OPERATOR,
                {},
            )
        assert drifted.value.code is ErrorCode.FINGERPRINT_DRIFTED
        assert drifted.value.details == {"reason": "head_sha_mismatch"}

        # Delete preset and verify 404 on second delete.
        deleted = await cross_review_domain.run(
            None,
            op_by_id["cross_review.presets_delete"],
            {"preset_id": "bench-preset"},
            api_v1.OPERATOR,
            {},
        )
        assert deleted == {"preset_id": "bench-preset", "deleted": True}

        with pytest.raises(PublicOpError) as missing:
            await cross_review_domain.run(
                None,
                op_by_id["cross_review.presets_delete"],
                {"preset_id": "bench-preset"},
                api_v1.OPERATOR,
                {},
            )
        assert missing.value.code is ErrorCode.NOT_FOUND

    asyncio.run(run_handlers())
