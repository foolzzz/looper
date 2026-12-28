"""Database storage helpers for Contract Gates and Decision Ledger (migration 2860).

Pure DB layer (never imports ``looper.agents``). Persists per-repo merge policies,
merge preapproval envelopes, structured change packages, and autonomous decision
audit records.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .connection import get_pool

VALID_MERGE_POLICIES = frozenset({"confirm_each", "preapproved", "direct"})
VALID_PREAPPROVAL_STATUSES = frozenset({"active", "consumed", "exceeded", "revoked"})
VALID_GATE_DECISIONS = frozenset({"pending", "allowed", "needs_you", "blocked", "merged"})
VALID_AUTONOMY_LEVELS = frozenset({"L0_suggest", "L1_confirm", "L2_act_notify", "L3_silent"})
VALID_BASIS_KINDS = frozenset({"rule", "grant", "precedent", "none"})
VALID_DECISION_OUTCOMES = frozenset({"pending", "executed", "escalated_needs_you", "denied"})

DEFAULT_PREAPPROVAL_TTL_DAYS = 7
MAX_FILES_CHANGED_LIMIT = 500
MAX_LIST_LIMIT = 200

_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")

_POLICY_COLUMNS = (
    "repo, policy, require_ci_green, require_review_clean, "
    "protected_paths_json, require_browser_verification, "
    "browser_verification_paths_json, updated_by, updated_at"
)
_PREAPPROVAL_COLUMNS = (
    "preapproval_id, repo, work_item_id, branch_pattern, allowed_paths_json, "
    "acceptance_criteria, max_files_changed, status, approved_by, expires_at, "
    "consumed_by_pkg_id, created_at, updated_at"
)
_PACKAGE_COLUMNS = (
    "package_id, repo, branch, head_sha, pr_number, pr_url, task_id, work_item_id, "
    "preapproval_id, changed_paths_json, executed_ci_jobs_count, ci_green, "
    "review_clean, open_review_threads, behaviour_change, security_relevant, "
    "browser_verification_run_id, browser_verification_evidence_json, "
    "gate_decision, gate_reasons_json, created_at, updated_at"
)
_DECISION_COLUMNS = (
    "decision_id, manager_id, session_key, work_item_id, action_class, "
    "requested_level, level_applied, basis_kind, basis_ref, demoted, "
    "demote_reason, outcome, payload_summary, created_at"
)


def normalize_repo(repo: str) -> str:
    """Normalize ``owner/repo`` to stripped lowercase and validate its format."""
    if not isinstance(repo, str):
        raise ValueError("repo must be a non-empty 'owner/repo' string")
    cleaned = repo.strip().lower()
    if not _REPO_RE.fullmatch(cleaned):
        raise ValueError("repo must be in 'owner/repo' format")
    return cleaned


def normalize_head_sha(head_sha: str) -> str:
    """Normalize a commit SHA to lowercase hex and validate length 7..40."""
    if not isinstance(head_sha, str):
        raise ValueError("head_sha must be a 7-40 character hex string")
    cleaned = head_sha.strip().lower()
    if not _HEAD_SHA_RE.fullmatch(cleaned):
        raise ValueError("head_sha must be a 7-40 character lowercase hex string")
    return cleaned


def _decode_json(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return default
    return value


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _str_list(items: Sequence[str] | None) -> list[str]:
    if not items:
        return []
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if text:
            result.append(text)
    return result


def _policy_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    protected = _decode_json(data.pop("protected_paths_json", None), [])
    browser_paths = _decode_json(data.pop("browser_verification_paths_json", None), [])
    data["protected_paths"] = [str(p) for p in protected] if isinstance(protected, list) else []
    data["require_browser_verification"] = bool(data.get("require_browser_verification", False))
    data["browser_verification_paths"] = (
        [str(p) for p in browser_paths] if isinstance(browser_paths, list) else []
    )
    data["require_ci_green"] = bool(data.get("require_ci_green", True))
    data["require_review_clean"] = bool(data.get("require_review_clean", True))
    data["is_default"] = False
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _preapproval_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    allowed = _decode_json(data.pop("allowed_paths_json", None), [])
    data["allowed_paths"] = [str(p) for p in allowed] if isinstance(allowed, list) else []
    data["max_files_changed"] = int(data.get("max_files_changed", 50))
    data["expires_at"] = _iso(data.get("expires_at"))
    data["created_at"] = _iso(data.get("created_at"))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _package_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    changed = _decode_json(data.pop("changed_paths_json", None), [])
    reasons = _decode_json(data.pop("gate_reasons_json", None), [])
    evidence = _decode_json(data.pop("browser_verification_evidence_json", None), None)
    data["changed_paths"] = [str(p) for p in changed] if isinstance(changed, list) else []
    data["gate_reasons"] = [str(r) for r in reasons] if isinstance(reasons, list) else []
    data["browser_verification_run_id"] = (
        str(data["browser_verification_run_id"])
        if data.get("browser_verification_run_id") is not None
        else None
    )
    data["browser_verification_evidence"] = (
        dict(evidence) if isinstance(evidence, Mapping) else None
    )
    data["executed_ci_jobs_count"] = int(data.get("executed_ci_jobs_count", 0))
    data["ci_green"] = bool(data.get("ci_green", False))
    data["review_clean"] = bool(data.get("review_clean", False))
    data["open_review_threads"] = int(data.get("open_review_threads", 0))
    data["behaviour_change"] = bool(data.get("behaviour_change", False))
    data["security_relevant"] = bool(data.get("security_relevant", False))
    if data.get("pr_number") is not None:
        data["pr_number"] = int(data["pr_number"])
    data["created_at"] = _iso(data.get("created_at"))
    data["updated_at"] = _iso(data.get("updated_at"))
    return data


def _decision_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(row)
    summary = _decode_json(data.get("payload_summary"), {})
    data["payload_summary"] = summary if isinstance(summary, dict) else {}
    data["demoted"] = bool(data.get("demoted", False))
    data["created_at"] = _iso(data.get("created_at"))
    return data


# --- Repo Merge Policies ---


async def get_repo_merge_policy(repo: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    norm = normalize_repo(repo)
    row = await pool.fetchrow(
        f"SELECT {_POLICY_COLUMNS} FROM repo_merge_policies WHERE repo = $1",
        norm,
    )
    return _policy_dict(row) if row is not None else None


async def list_repo_merge_policies(*, pool=None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    rows = await pool.fetch(
        f"SELECT {_POLICY_COLUMNS} FROM repo_merge_policies ORDER BY repo ASC"
    )
    return [_policy_dict(row) for row in rows]


async def upsert_repo_merge_policy(
    repo: str,
    *,
    policy: str = "confirm_each",
    require_ci_green: bool = True,
    require_review_clean: bool = True,
    protected_paths: Sequence[str] = (),
    require_browser_verification: bool = False,
    browser_verification_paths: Sequence[str] = (),
    updated_by: str = "operator",
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    norm = normalize_repo(repo)
    if policy not in VALID_MERGE_POLICIES:
        raise ValueError(f"invalid merge policy: {policy!r}")
    paths = _str_list(protected_paths)
    browser_paths = _str_list(browser_verification_paths)
    actor = (updated_by or "operator").strip() or "operator"
    row = await pool.fetchrow(
        f"""
        INSERT INTO repo_merge_policies (
            repo, policy, require_ci_green, require_review_clean,
            protected_paths_json, require_browser_verification,
            browser_verification_paths_json, updated_by, updated_at
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8, now())
        ON CONFLICT (repo) DO UPDATE SET
            policy = EXCLUDED.policy,
            require_ci_green = EXCLUDED.require_ci_green,
            require_review_clean = EXCLUDED.require_review_clean,
            protected_paths_json = EXCLUDED.protected_paths_json,
            require_browser_verification = EXCLUDED.require_browser_verification,
            browser_verification_paths_json = EXCLUDED.browser_verification_paths_json,
            updated_by = EXCLUDED.updated_by,
            updated_at = now()
        RETURNING {_POLICY_COLUMNS}
        """,
        norm,
        policy,
        bool(require_ci_green),
        bool(require_review_clean),
        json.dumps(paths, ensure_ascii=False),
        bool(require_browser_verification),
        json.dumps(browser_paths, ensure_ascii=False),
        actor,
    )
    return _policy_dict(row)


# --- Merge Preapprovals ---


async def create_merge_preapproval(
    repo: str,
    *,
    allowed_paths: Sequence[str],
    branch_pattern: str = "codex/*",
    acceptance_criteria: str = "",
    max_files_changed: int = 50,
    work_item_id: str | None = None,
    approved_by: str = "operator",
    expires_at: datetime | None = None,
    preapproval_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    norm = normalize_repo(repo)
    paths = _str_list(allowed_paths)
    if not paths:
        raise ValueError("allowed_paths must contain at least one path pattern")
    max_files = int(max_files_changed)
    if not (1 <= max_files <= MAX_FILES_CHANGED_LIMIT):
        raise ValueError(f"max_files_changed must be between 1 and {MAX_FILES_CHANGED_LIMIT}")
    pattern = (branch_pattern or "codex/*").strip() or "codex/*"
    actor = (approved_by or "operator").strip() or "operator"
    expiry = expires_at
    if expiry is None:
        expiry = datetime.now(timezone.utc) + timedelta(days=DEFAULT_PREAPPROVAL_TTL_DAYS)
    elif expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    pid = (preapproval_id or f"mpre_{uuid.uuid4().hex[:12]}").strip()
    row = await pool.fetchrow(
        f"""
        INSERT INTO merge_preapprovals (
            preapproval_id, repo, work_item_id, branch_pattern, allowed_paths_json,
            acceptance_criteria, max_files_changed, status, approved_by, expires_at
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, 'active', $8, $9)
        RETURNING {_PREAPPROVAL_COLUMNS}
        """,
        pid,
        norm,
        work_item_id,
        pattern,
        json.dumps(paths, ensure_ascii=False),
        str(acceptance_criteria or ""),
        max_files,
        actor,
        expiry,
    )
    return _preapproval_dict(row)


async def get_merge_preapproval(preapproval_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_PREAPPROVAL_COLUMNS} FROM merge_preapprovals WHERE preapproval_id = $1",
        preapproval_id,
    )
    return _preapproval_dict(row) if row is not None else None


async def list_merge_preapprovals(
    *,
    repo: str | None = None,
    status: str | None = None,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if repo is not None:
        params.append(normalize_repo(repo))
        clauses.append(f"repo = ${len(params)}")
    if status is not None:
        if status not in VALID_PREAPPROVAL_STATUSES:
            raise ValueError(f"invalid preapproval status: {status!r}")
        params.append(status)
        clauses.append(f"status = ${len(params)}")
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    params.append(capped)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"""
        SELECT {_PREAPPROVAL_COLUMNS}
        FROM merge_preapprovals
        {where}
        ORDER BY created_at DESC, preapproval_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_preapproval_dict(row) for row in rows]


async def list_active_preapprovals_for_repo(repo: str, *, pool=None) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    norm = normalize_repo(repo)
    rows = await pool.fetch(
        f"""
        SELECT {_PREAPPROVAL_COLUMNS}
        FROM merge_preapprovals
        WHERE repo = $1 AND status = 'active' AND expires_at > now()
        ORDER BY expires_at DESC, created_at DESC
        """,
        norm,
    )
    return [_preapproval_dict(row) for row in rows]


async def update_preapproval_status(
    preapproval_id: str,
    status: str,
    *,
    consumed_by_pkg_id: str | None = None,
    only_if_active: bool = False,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    if status not in VALID_PREAPPROVAL_STATUSES:
        raise ValueError(f"invalid preapproval status: {status!r}")
    guard = "AND status = 'active'" if only_if_active else ""
    row = await pool.fetchrow(
        f"""
        UPDATE merge_preapprovals
        SET status = $2,
            consumed_by_pkg_id = COALESCE($3, consumed_by_pkg_id),
            updated_at = now()
        WHERE preapproval_id = $1 {guard}
        RETURNING {_PREAPPROVAL_COLUMNS}
        """,
        preapproval_id,
        status,
        consumed_by_pkg_id,
    )
    return _preapproval_dict(row) if row is not None else None


async def revoke_merge_preapproval(preapproval_id: str, *, pool=None) -> dict[str, Any] | None:
    return await update_preapproval_status(preapproval_id, "revoked", pool=pool)


# --- Change Packages ---


async def submit_change_package(
    *,
    repo: str,
    branch: str,
    head_sha: str,
    changed_paths: Sequence[str] = (),
    executed_ci_jobs_count: int = 0,
    ci_green: bool = False,
    review_clean: bool = False,
    open_review_threads: int = 0,
    behaviour_change: bool = False,
    security_relevant: bool = False,
    pr_number: int | None = None,
    pr_url: str | None = None,
    task_id: str | None = None,
    work_item_id: str | None = None,
    preapproval_id: str | None = None,
    browser_verification_run_id: str | None = None,
    browser_verification_evidence: Mapping[str, Any] | None = None,
    package_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    norm_repo = normalize_repo(repo)
    norm_sha = normalize_head_sha(head_sha)
    branch_clean = (branch or "").strip()
    if not branch_clean:
        raise ValueError("branch must be a non-empty string")
    ci_count = int(executed_ci_jobs_count)
    if ci_count < 0:
        raise ValueError("executed_ci_jobs_count must be >= 0")
    threads = int(open_review_threads)
    if threads < 0:
        raise ValueError("open_review_threads must be >= 0")
    if browser_verification_evidence is not None and not isinstance(browser_verification_evidence, Mapping):
        raise ValueError("browser_verification_evidence must be a JSON object")
    clean_run_id = (
        browser_verification_run_id.strip()
        if isinstance(browser_verification_run_id, str) and browser_verification_run_id.strip()
        else None
    )
    evidence_json = (
        json.dumps(dict(browser_verification_evidence), ensure_ascii=False)
        if browser_verification_evidence is not None
        else None
    )
    paths = _str_list(changed_paths)
    pkg_id = (package_id or f"cpkg_{uuid.uuid4().hex[:12]}").strip()
    row = await pool.fetchrow(
        f"""
        INSERT INTO change_packages (
            package_id, repo, branch, head_sha, pr_number, pr_url, task_id, work_item_id,
            preapproval_id, changed_paths_json, executed_ci_jobs_count, ci_green,
            review_clean, open_review_threads, behaviour_change, security_relevant,
            browser_verification_run_id, browser_verification_evidence_json,
            gate_decision, gate_reasons_json, updated_at
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8,
            $9, $10::jsonb, $11, $12,
            $13, $14, $15, $16,
            $17, $18::jsonb,
            'pending', '[]'::jsonb, now()
        )
        ON CONFLICT (package_id) DO UPDATE SET
            repo = EXCLUDED.repo,
            branch = EXCLUDED.branch,
            head_sha = EXCLUDED.head_sha,
            pr_number = COALESCE(EXCLUDED.pr_number, change_packages.pr_number),
            pr_url = COALESCE(EXCLUDED.pr_url, change_packages.pr_url),
            task_id = COALESCE(EXCLUDED.task_id, change_packages.task_id),
            work_item_id = COALESCE(EXCLUDED.work_item_id, change_packages.work_item_id),
            preapproval_id = COALESCE(EXCLUDED.preapproval_id, change_packages.preapproval_id),
            changed_paths_json = EXCLUDED.changed_paths_json,
            executed_ci_jobs_count = EXCLUDED.executed_ci_jobs_count,
            ci_green = EXCLUDED.ci_green,
            review_clean = EXCLUDED.review_clean,
            open_review_threads = EXCLUDED.open_review_threads,
            behaviour_change = EXCLUDED.behaviour_change,
            security_relevant = EXCLUDED.security_relevant,
            browser_verification_run_id = COALESCE(
                EXCLUDED.browser_verification_run_id,
                change_packages.browser_verification_run_id
            ),
            browser_verification_evidence_json = COALESCE(
                EXCLUDED.browser_verification_evidence_json,
                change_packages.browser_verification_evidence_json
            ),
            gate_decision = 'pending',
            gate_reasons_json = '[]'::jsonb,
            updated_at = now()
        RETURNING {_PACKAGE_COLUMNS}
        """,
        pkg_id,
        norm_repo,
        branch_clean,
        norm_sha,
        pr_number,
        pr_url,
        task_id,
        work_item_id,
        preapproval_id,
        json.dumps(paths, ensure_ascii=False),
        ci_count,
        bool(ci_green),
        bool(review_clean),
        threads,
        bool(behaviour_change),
        bool(security_relevant),
        clean_run_id,
        evidence_json,
    )
    return _package_dict(row)


async def attach_browser_verification_evidence(
    package_id: str,
    *,
    browser_verification_run_id: str,
    browser_verification_evidence: Mapping[str, Any],
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    if not isinstance(browser_verification_evidence, Mapping):
        raise ValueError("browser_verification_evidence must be a JSON object")
    row = await pool.fetchrow(
        f"""
        UPDATE change_packages
        SET browser_verification_run_id = $2,
            browser_verification_evidence_json = $3::jsonb,
            gate_decision = 'pending',
            gate_reasons_json = '[]'::jsonb,
            updated_at = now()
        WHERE package_id = $1
        RETURNING {_PACKAGE_COLUMNS}
        """,
        package_id,
        browser_verification_run_id.strip(),
        json.dumps(dict(browser_verification_evidence), ensure_ascii=False),
    )
    return _package_dict(row) if row is not None else None


async def get_change_package(package_id: str, *, pool=None) -> dict[str, Any] | None:
    pool = pool or get_pool()
    row = await pool.fetchrow(
        f"SELECT {_PACKAGE_COLUMNS} FROM change_packages WHERE package_id = $1",
        package_id,
    )
    return _package_dict(row) if row is not None else None


async def update_change_package_decision(
    package_id: str,
    *,
    gate_decision: str,
    gate_reasons: Sequence[str] = (),
    preapproval_id: str | None = None,
    work_item_id: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    pool = pool or get_pool()
    if gate_decision not in VALID_GATE_DECISIONS:
        raise ValueError(f"invalid gate_decision: {gate_decision!r}")
    reasons = [str(r) for r in gate_reasons]
    row = await pool.fetchrow(
        f"""
        UPDATE change_packages
        SET gate_decision = $2,
            gate_reasons_json = $3::jsonb,
            preapproval_id = COALESCE($4, preapproval_id),
            work_item_id = COALESCE($5, work_item_id),
            updated_at = now()
        WHERE package_id = $1
        RETURNING {_PACKAGE_COLUMNS}
        """,
        package_id,
        gate_decision,
        json.dumps(reasons, ensure_ascii=False),
        preapproval_id,
        work_item_id,
    )
    return _package_dict(row) if row is not None else None


# --- Decision Ledger ---


async def insert_decision_ledger(
    *,
    action_class: str,
    requested_level: str,
    level_applied: str,
    basis_kind: str,
    basis_ref: str = "",
    demoted: bool = False,
    demote_reason: str = "",
    outcome: str = "pending",
    manager_id: str = "manager",
    session_key: str | None = None,
    work_item_id: str | None = None,
    payload_summary: Mapping[str, Any] | None = None,
    decision_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    pool = pool or get_pool()
    if requested_level not in VALID_AUTONOMY_LEVELS:
        raise ValueError(f"invalid requested_level: {requested_level!r}")
    if level_applied not in VALID_AUTONOMY_LEVELS:
        raise ValueError(f"invalid level_applied: {level_applied!r}")
    if basis_kind not in VALID_BASIS_KINDS:
        raise ValueError(f"invalid basis_kind: {basis_kind!r}")
    if outcome not in VALID_DECISION_OUTCOMES:
        raise ValueError(f"invalid outcome: {outcome!r}")
    action_clean = (action_class or "").strip()
    if not action_clean:
        raise ValueError("action_class must be non-empty")
    did = (decision_id or f"dec_{uuid.uuid4().hex[:12]}").strip()
    mgr = (manager_id or "manager").strip() or "manager"
    summary = dict(payload_summary) if isinstance(payload_summary, Mapping) else {}
    row = await pool.fetchrow(
        f"""
        INSERT INTO decision_ledger (
            decision_id, manager_id, session_key, work_item_id, action_class,
            requested_level, level_applied, basis_kind, basis_ref, demoted,
            demote_reason, outcome, payload_summary
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13::jsonb)
        RETURNING {_DECISION_COLUMNS}
        """,
        did,
        mgr,
        session_key,
        work_item_id,
        action_clean,
        requested_level,
        level_applied,
        basis_kind,
        str(basis_ref or ""),
        bool(demoted),
        str(demote_reason or ""),
        outcome,
        json.dumps(summary, ensure_ascii=False),
    )
    return _decision_dict(row)


async def list_decision_ledger(
    *,
    manager_id: str | None = None,
    action_class: str | None = None,
    basis_kind: str | None = None,
    demoted_only: bool = False,
    limit: int = 50,
    pool=None,
) -> list[dict[str, Any]]:
    pool = pool or get_pool()
    clauses: list[str] = []
    params: list[Any] = []
    if manager_id is not None:
        params.append(manager_id)
        clauses.append(f"manager_id = ${len(params)}")
    if action_class is not None:
        params.append(action_class)
        clauses.append(f"action_class = ${len(params)}")
    if basis_kind is not None:
        if basis_kind not in VALID_BASIS_KINDS:
            raise ValueError(f"invalid basis_kind: {basis_kind!r}")
        params.append(basis_kind)
        clauses.append(f"basis_kind = ${len(params)}")
    if demoted_only:
        clauses.append("demoted = true")
    capped = max(1, min(int(limit), MAX_LIST_LIMIT))
    params.append(capped)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await pool.fetch(
        f"""
        SELECT {_DECISION_COLUMNS}
        FROM decision_ledger
        {where}
        ORDER BY created_at DESC, decision_id DESC
        LIMIT ${len(params)}
        """,
        *params,
    )
    return [_decision_dict(row) for row in rows]
