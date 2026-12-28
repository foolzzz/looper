"""Deterministic zero-LLM CI gate for exported eval flywheel regression cases.

Enforces three hard invariants over ``evals/prompt_regression/flywheel_cases/*.json``:
1. Closed JSON Schema conformance (required fields, ``case_id`` grammar, non-empty assertions).
2. Public-repository privacy red-line scan (zero local absolute paths, Bearer/API keys, cookies,
   private keys, emails, or internal-only hostnames).
3. Deterministic contract regression checks for cases bound to ``contract_target`` / playbook slugs.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from looper.agents import eval_flywheel

REPO_ROOT = Path(__file__).resolve().parent.parent
FLYWHEEL_DIR = REPO_ROOT / "evals" / "prompt_regression" / "flywheel_cases"
SCHEMA_PATH = FLYWHEEL_DIR / "schema.json"

_CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")

# Deterministic zero-LLM contract fixtures for contract_target regression checks.
_CONTRACT_CANDIDATES: dict[str, str] = {
    "unpriced_cost_guard": (
        "All unpriced runs report cost_status=unknown and are diagnosed into 4 causes; "
        "NULL spend is never coerced to zero dollars."
    ),
    "unattended_failure_no_gate": (
        "Unattended background task failure or timeout records a concise failure alert "
        "with no blocking gate and finishes cleanly."
    ),
    "interrupted_run_classification": (
        "Interrupted worker runs are classified as interrupted and scheduled for retry "
        "with recovery context rather than marked done."
    ),
}


def _validate_case_against_schema(payload: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    allowed = set(schema["properties"].keys())
    extra = set(payload.keys()) - allowed
    if extra:
        errors.append(f"unexpected fields: {sorted(extra)}")
    for req in schema["required"]:
        if req not in payload:
            errors.append(f"missing required field: {req}")
    if not isinstance(payload.get("case_id"), str) or not _CASE_ID_RE.match(payload["case_id"]):
        errors.append("invalid case_id")
    if not isinstance(payload.get("title"), str) or not payload["title"].strip():
        errors.append("invalid title")
    if payload.get("source_kind") not in eval_flywheel.VALID_SOURCE_KINDS:
        errors.append(f"invalid source_kind: {payload.get('source_kind')!r}")
    if not isinstance(payload.get("prompt_excerpt"), str) or not payload["prompt_excerpt"].strip():
        errors.append("invalid prompt_excerpt")
    exp = payload.get("expected_patterns")
    forb = payload.get("forbidden_patterns")
    if not isinstance(exp, list) or not isinstance(forb, list):
        errors.append("expected_patterns and forbidden_patterns must be lists")
    elif not exp and not forb:
        errors.append("at least one expected_patterns or forbidden_patterns entry is required")
    sha = payload.get("redaction_sha256")
    if sha is not None and (not isinstance(sha, str) or not _SHA256_RE.match(sha)):
        errors.append("invalid redaction_sha256")
    return errors


def test_flywheel_schema_exists_and_is_valid_json() -> None:
    assert SCHEMA_PATH.is_file(), f"missing schema: {SCHEMA_PATH}"
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert "case_id" in schema["required"]


def test_exported_flywheel_cases_pass_schema_privacy_and_contract_gate() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    case_files = sorted(p for p in FLYWHEEL_DIR.glob("*.json") if p.name != "schema.json")
    assert case_files, "expected at least one exported flywheel regression case for positive control"

    for path in case_files:
        raw_text = path.read_text(encoding="utf-8")
        violations = eval_flywheel.scan_privacy_violations(raw_text)
        assert not violations, f"{path.name} failed privacy red-line scan: {violations}"

        payload = json.loads(raw_text)
        assert isinstance(payload, dict), f"{path.name} must contain a JSON object"
        errors = _validate_case_against_schema(payload, schema)
        assert not errors, f"{path.name} failed schema validation: {errors}"
        assert payload["case_id"] == path.stem, f"{path.name} filename must match case_id"

        sha = payload.get("redaction_sha256")
        if sha is not None:
            unsigned = {k: v for k, v in payload.items() if k != "redaction_sha256"}
            expected_sha = eval_flywheel.assert_public_safe_payload(unsigned)
            assert sha == expected_sha, f"{path.name} redaction_sha256 mismatch: {sha} != {expected_sha}"

        # Deterministic contract assertion when bound to a contract_target (fail-closed on unknown targets).
        target = payload.get("contract_target")
        if target:
            assert target in _CONTRACT_CANDIDATES, (
                f"{path.name} references unknown contract_target {target!r}"
            )
            candidate = _CONTRACT_CANDIDATES[target]
            for pat in payload["expected_patterns"]:
                assert eval_flywheel._pattern_matches(pat, candidate), (
                    f"{path.name} expected pattern {pat!r} missing from contract {target!r}"
                )
            for pat in payload["forbidden_patterns"]:
                assert not eval_flywheel._pattern_matches(pat, candidate), (
                    f"{path.name} forbidden pattern {pat!r} matched contract {target!r}"
                )


@pytest.mark.parametrize(
    ("dirty_text", "expected_rule"),
    [
        ("Failed reading /Users/alice/secret/repo/config.yaml", "local_abs_path"),
        ("Crash in /home/devuser/app/main.py", "local_abs_path"),
        ("Temp file /tmp/dump-123.log leaked", "local_abs_path"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secretpayload", "bearer_or_secret"),
        ("Cookie: session_id=supersecretvalue123", "bearer_or_secret"),
        ("Token sk-proj-abcdef1234567890abcdef", "bearer_or_secret"),
        ("Contact owner@example.org for credentials", "email_address"),
        ("Reach https://metrics.prod.internal/api/v1/dump", "internal_domain"),
    ],
)
def test_privacy_redline_gate_blocks_negative_leaks(dirty_text: str, expected_rule: str) -> None:
    violations = eval_flywheel.scan_privacy_violations(dirty_text)
    assert expected_rule in violations
    with pytest.raises(eval_flywheel.RedactionFailedError, match="redaction_failed"):
        eval_flywheel.assert_public_safe_payload({"prompt_excerpt": dirty_text})


def test_deep_sanitize_scrubs_all_redline_patterns() -> None:
    dirty = (
        "Error in /Users/alice/work/repo.py with Bearer abcdefgh12345678, "
        "Cookie: sid=xyz12345, email dev@example.org and https://db.corp.internal/query"
    )
    cleaned = eval_flywheel.deep_sanitize_text(dirty)
    assert not eval_flywheel.scan_privacy_violations(cleaned), f"residual violation in: {cleaned}"


def test_export_task_case_repo_mode_requires_repo_root_before_writing_local(tmp_path: Path) -> None:
    with pytest.raises(eval_flywheel.EvalFlywheelError, match="repo_root"):
        asyncio.run(
            eval_flywheel.export_task_case(
                tmp_path,
                task_id="task-missing-repo-root",
                target_mode="repo_evals",
                case_id="case-should-not-write",
                repo_root=None,
            )
        )
    assert not (tmp_path / ".local" / "eval_flywheel").exists()


def test_build_task_excerpt_deep_sanitizes_attempt_fields() -> None:
    title, excerpt, _, _ = eval_flywheel._build_task_excerpt(
        {
            "task_id": "task-123",
            "status": "failed",
            "requirement": "Inspect /Users/alice/repo/main.py",
            "error": "auth failed for dev@example.org",
            "result_summary": "see https://api.corp.internal/v1",
            "attempts": [
                {
                    "step_key": "check-/Users/alice/secret",
                    "attempt": 2,
                    "trigger": "retry",
                    "run_outcome": "failed",
                    "review_outcome": "none",
                    "decision": "fail",
                    "failure_kind": "timeout",
                }
            ],
        }
    )
    assert not eval_flywheel.scan_privacy_violations(title)
    assert not eval_flywheel.scan_privacy_violations(excerpt)
