"""Code-level Contract Gates and DecisionLedger enforcement engine (M1 Track C).

All merge gate checks and autonomous decision demotion rules are enforced
deterministically in Python rather than relying on prompt compliance.
Default-off guard: ``contract_gates.enabled`` defaults to ``False`` in
``system_settings`` so existing installations experience zero behavior drift.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import contract_gates as db_contract_gates
from ..db import digital_employee_autonomy as db_autonomy
from ..db import embedded_browser as db_embedded
from ..db import system_settings as db_settings
from .browser.verifier import build_browser_verification_evidence

logger = logging.getLogger(__name__)

ENABLED_KEY = "contract_gates.enabled"
DEFAULT_AUTONOMY_LEVEL = "L1_confirm"
MAX_BROWSER_EVIDENCE_AGE_HOURS = 24

_DEMOTION_STEP: dict[str, str] = {
    "L3_silent": "L2_act_notify",
    "L2_act_notify": "L1_confirm",
    "L1_confirm": "L0_suggest",
    "L0_suggest": "L0_suggest",
}

_ESCALATION_LEVELS = frozenset({"L0_suggest", "L1_confirm"})

NeedsYouHook = Callable[[dict[str, Any]], Awaitable[str | None]]


class ContractGateError(ValueError):
    """Domain error raised by contract gate operations."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


class ContractGateBlockedError(ContractGateError):
    """Raised when a merge or autonomous action is blocked or escalated to Needs You."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__("blocked", message, details=details)


@dataclass(frozen=True)
class MergeGateEvaluation:
    """Deterministic result of evaluating a change package against policy and preapproval."""

    gate_decision: str  # "allowed" | "needs_you" | "blocked"
    gate_reasons: tuple[str, ...]
    mark_preapproval_exceeded: bool = False
    exceeded_paths: tuple[str, ...] = ()
    matched_protected_paths: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.gate_decision == "allowed"


@dataclass(frozen=True)
class DecisionEnforcement:
    """Deterministic result of enforcing basis-backed autonomy level rules."""

    requested_level: str
    level_applied: str
    basis_kind: str
    demoted: bool
    demote_reason: str
    outcome: str  # "executed" | "escalated_needs_you"

    @property
    def allowed(self) -> bool:
        return self.outcome == "executed"


# --- Feature Switch (Default-Off Guard) ---


def parse_bool_setting(raw: str | None, *, default: bool = False) -> bool:
    if raw is None:
        return default
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return default


async def is_enabled(*, pool=None) -> bool:
    """Return True only when ``contract_gates.enabled`` is explicitly enabled."""
    rows = await db_settings.get_settings([ENABLED_KEY], pool=pool)
    return parse_bool_setting(rows.get(ENABLED_KEY), default=False)


async def set_enabled(enabled: bool | None, *, pool=None) -> bool:
    """Persist ``contract_gates.enabled`` (None clears the row back to default False)."""
    value = None if enabled is None else ("true" if enabled else "false")
    await db_settings.put_settings({ENABLED_KEY: value}, pool=pool)
    return bool(enabled) if enabled is not None else False


# --- Path & Branch Matching ---


def normalize_relative_path(path: str) -> str | None:
    """Normalize a repository-relative POSIX path; return None on traversal or absolute path."""
    if not isinstance(path, str):
        return None
    raw = path.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return None
    if raw.startswith("/"):
        return None
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        return None
    parts = [seg for seg in raw.split("/") if seg != ""]
    if not parts or any(seg in (".", "..") for seg in parts):
        return None
    return "/".join(parts)


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern (supporting ``**``, ``*``, ``?``) to an anchored regex."""
    norm = pattern.strip()
    while norm.startswith("./"):
        norm = norm[2:]
    i = 0
    n = len(norm)
    out: list[str] = ["^"]
    while i < n:
        if norm[i : i + 3] == "**/":
            out.append("(?:.+/)?")
            i += 3
        elif norm[i : i + 3] == "/**":
            out.append("(?:/.*)?")
            i += 3
        elif norm[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif norm[i] == "*":
            out.append("[^/]*")
            i += 1
        elif norm[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(norm[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def path_matches_pattern(path: str, pattern: str) -> bool:
    """Return True when a safe relative ``path`` matches ``pattern``."""
    safe_path = normalize_relative_path(path)
    if safe_path is None:
        return False
    if not isinstance(pattern, str) or not pattern.strip():
        return False
    raw_pat = pattern.strip()
    if raw_pat.startswith("/") or "\\" in raw_pat or "\x00" in raw_pat:
        return False
    if any(seg == ".." for seg in raw_pat.split("/")):
        return False
    return _glob_to_regex(raw_pat).match(safe_path) is not None


def path_matches_any(path: str, patterns: Sequence[str]) -> bool:
    return any(path_matches_pattern(path, pat) for pat in patterns)


def branch_matches_pattern(branch: str, pattern: str) -> bool:
    branch_clean = (branch or "").strip()
    pat_clean = (pattern or "").strip()
    if not branch_clean or not pat_clean:
        return False
    return fnmatch.fnmatchcase(branch_clean, pat_clean)


# --- Default Policy ---


def default_repo_policy(repo: str) -> dict[str, Any]:
    """Fallback strictest policy (``confirm_each``) for repos without an explicit row."""
    norm = db_contract_gates.normalize_repo(repo)
    return {
        "repo": norm,
        "policy": "confirm_each",
        "require_ci_green": True,
        "require_review_clean": True,
        "protected_paths": [],
        "require_browser_verification": False,
        "browser_verification_paths": [],
        "updated_by": "system_default",
        "updated_at": None,
        "is_default": True,
    }


def _parse_iso_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return None


# --- Deterministic Merge Gate Engine ---


def evaluate_merge_gate_rules(
    package: Mapping[str, Any],
    policy: Mapping[str, Any],
    preapproval: Mapping[str, Any] | None = None,
    *,
    now: datetime | None = None,
) -> MergeGateEvaluation:
    """Evaluate a change package deterministically against hard rules, policy, and preapproval.

    Short-circuit order:
    1. Hard baseline checks (non-waivable under any policy):
       - ``executed_ci_jobs_count <= 0`` -> ``blocked`` (``no_ci_jobs_executed``)
       - ``require_ci_green and not ci_green`` -> ``blocked`` (``ci_not_green``)
       - ``require_review_clean and (not review_clean or open_review_threads > 0)`` ->
         ``blocked`` (``unresolved_review_threads``)
    2. High-risk mandatory escalation (overrides ``preapproved`` and ``direct``):
       - ``security_relevant`` -> ``needs_you`` (``security_relevant_change``)
       - ``behaviour_change`` -> ``needs_you`` (``behaviour_change_detected``)
       - invalid/traversal changed path -> ``needs_you`` (``invalid_changed_path``)
       - changed path hitting ``protected_paths`` -> ``needs_you`` (``protected_path_touched``)
    3. Repository merge policy:
       - ``confirm_each`` -> ``needs_you`` (``repo_policy_confirm_each``)
       - ``preapproved`` -> requires active, non-expired preapproval whose ``branch_pattern``,
         ``allowed_paths``, and ``max_files_changed`` cover all changed paths; out-of-scope
         paths mark the preapproval ``exceeded`` and return ``needs_you``
         (``preapproval_paths_exceeded``)
       - ``direct`` -> ``allowed``
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    # 1. Hard baseline checks (never waivable)
    blocked_reasons: list[str] = []
    if int(package.get("executed_ci_jobs_count", 0)) <= 0:
        blocked_reasons.append("no_ci_jobs_executed")
    if bool(policy.get("require_ci_green", True)) and not bool(package.get("ci_green", False)):
        blocked_reasons.append("ci_not_green")
    if bool(policy.get("require_review_clean", True)) and (
        not bool(package.get("review_clean", False))
        or int(package.get("open_review_threads", 0)) > 0
    ):
        blocked_reasons.append("unresolved_review_threads")
    if blocked_reasons:
        return MergeGateEvaluation(
            gate_decision="blocked",
            gate_reasons=tuple(blocked_reasons),
        )

    changed_paths = [str(p) for p in (package.get("changed_paths") or ())]

    # 1.5. Deterministic browser self-verification gate (default-off for non-browser repos)
    browser_stale = False
    if bool(policy.get("require_browser_verification", False)):
        browser_paths = [str(p) for p in (policy.get("browser_verification_paths") or ())]
        browser_triggered = (not browser_paths) or any(
            path_matches_any(p, browser_paths) for p in changed_paths
        )
        if browser_triggered:
            evidence = package.get("browser_verification_evidence")
            if not isinstance(evidence, Mapping) or not evidence:
                return MergeGateEvaluation(
                    gate_decision="blocked",
                    gate_reasons=("browser_verification_missing",),
                )
            verdict = str(evidence.get("verdict") or "")
            console_error_cnt = int(evidence.get("console_error_cnt", 0) or 0)
            network_5xx_cnt = int(evidence.get("network_5xx_cnt", 0) or 0)
            assertions_total = int(evidence.get("assertions_total", 0) or 0)
            assertions_passed = int(evidence.get("assertions_passed", 0) or 0)
            if (
                verdict != "pass"
                or console_error_cnt > 0
                or network_5xx_cnt > 0
                or assertions_passed < assertions_total
            ):
                return MergeGateEvaluation(
                    gate_decision="blocked",
                    gate_reasons=("browser_verification_failed",),
                )
            verified_at = _parse_iso_datetime(evidence.get("verified_at"))
            if verified_at is None or (current_time - verified_at) > timedelta(
                hours=MAX_BROWSER_EVIDENCE_AGE_HOURS
            ):
                browser_stale = True

    # 2. High-risk overrides (supersede preapproved and direct)
    escalation_reasons: list[str] = []
    if browser_stale:
        escalation_reasons.append("browser_verification_stale")
    if bool(package.get("security_relevant", False)):
        escalation_reasons.append("security_relevant_change")
    if bool(package.get("behaviour_change", False)):
        escalation_reasons.append("behaviour_change_detected")

    protected_patterns = [str(p) for p in (policy.get("protected_paths") or ())]
    invalid_paths: list[str] = []
    matched_protected: list[str] = []
    for raw_path in changed_paths:
        if normalize_relative_path(raw_path) is None:
            invalid_paths.append(raw_path)
        elif protected_patterns and path_matches_any(raw_path, protected_patterns):
            matched_protected.append(raw_path)

    if invalid_paths:
        escalation_reasons.append("invalid_changed_path")
    if matched_protected:
        escalation_reasons.append("protected_path_touched")
    if escalation_reasons:
        return MergeGateEvaluation(
            gate_decision="needs_you",
            gate_reasons=tuple(escalation_reasons),
            matched_protected_paths=tuple(matched_protected),
        )

    # 3. Repository policy evaluation
    repo_policy = str(policy.get("policy") or "confirm_each")
    if repo_policy == "direct":
        return MergeGateEvaluation(gate_decision="allowed", gate_reasons=())

    if repo_policy == "preapproved":
        if preapproval is None:
            return MergeGateEvaluation(
                gate_decision="needs_you",
                gate_reasons=("no_active_preapproval",),
            )
        if str(preapproval.get("status")) != "active":
            return MergeGateEvaluation(
                gate_decision="needs_you",
                gate_reasons=("no_active_preapproval",),
            )
        expires_at = _parse_iso_datetime(preapproval.get("expires_at"))
        if expires_at is None or expires_at <= current_time:
            return MergeGateEvaluation(
                gate_decision="needs_you",
                gate_reasons=("no_active_preapproval",),
            )
        branch = str(package.get("branch") or "")
        branch_pattern = str(preapproval.get("branch_pattern") or "codex/*")
        if not branch_matches_pattern(branch, branch_pattern):
            return MergeGateEvaluation(
                gate_decision="needs_you",
                gate_reasons=("no_active_preapproval",),
            )

        allowed_paths = [str(p) for p in (preapproval.get("allowed_paths") or ())]
        max_files = int(preapproval.get("max_files_changed", 50))
        out_of_scope = [p for p in changed_paths if not path_matches_any(p, allowed_paths)]
        if out_of_scope or len(changed_paths) > max_files:
            return MergeGateEvaluation(
                gate_decision="needs_you",
                gate_reasons=("preapproval_paths_exceeded",),
                mark_preapproval_exceeded=True,
                exceeded_paths=tuple(out_of_scope),
            )
        return MergeGateEvaluation(gate_decision="allowed", gate_reasons=())

    # Default / confirm_each
    return MergeGateEvaluation(
        gate_decision="needs_you",
        gate_reasons=("repo_policy_confirm_each",),
    )


# --- DecisionLedger Auto-Demotion Rules ---


def demote_autonomy_level(level: str) -> str:
    """Step an autonomy level down by one tier (floor at ``L0_suggest``)."""
    if level not in _DEMOTION_STEP:
        raise ValueError(f"invalid autonomy level: {level!r}")
    return _DEMOTION_STEP[level]


def enforce_decision_policy(requested_level: str, basis_kind: str) -> DecisionEnforcement:
    """Enforce basis-backed autonomy: ``basis_kind == 'none'`` always demotes by one tier."""
    if requested_level not in db_contract_gates.VALID_AUTONOMY_LEVELS:
        raise ValueError(f"invalid requested_level: {requested_level!r}")
    if basis_kind not in db_contract_gates.VALID_BASIS_KINDS:
        raise ValueError(f"invalid basis_kind: {basis_kind!r}")

    if basis_kind == "none":
        applied = demote_autonomy_level(requested_level)
        demoted = True
        demote_reason = "no_basis_auto_demote"
    else:
        applied = requested_level
        demoted = False
        demote_reason = ""

    outcome = "escalated_needs_you" if applied in _ESCALATION_LEVELS else "executed"
    return DecisionEnforcement(
        requested_level=requested_level,
        level_applied=applied,
        basis_kind=basis_kind,
        demoted=demoted,
        demote_reason=demote_reason,
        outcome=outcome,
    )


# --- Async Service Operations ---


async def get_effective_repo_policy(repo: str, *, pool=None) -> dict[str, Any]:
    """Return the configured policy for ``repo`` or the default ``confirm_each`` policy."""
    stored = await db_contract_gates.get_repo_merge_policy(repo, pool=pool)
    return stored if stored is not None else default_repo_policy(repo)


async def resolve_authoritative_browser_evidence(
    browser_verification_run_id: str | None,
    fallback_evidence: Mapping[str, Any] | None = None,
    *,
    pool=None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Backfill authoritative ``browser_verification_evidence`` from DB when ``run_id`` is given.

    Overrides any client-supplied evidence summary to prevent self-reported ``verdict = "pass"``.
    Raises ``ContractGateError("browser_verification_run_not_found", ...)`` when ``run_id`` is unknown.
    """
    clean_run_id = (
        browser_verification_run_id.strip()
        if isinstance(browser_verification_run_id, str) and browser_verification_run_id.strip()
        else None
    )
    if clean_run_id is not None:
        run_row = await db_embedded.get_verification_run(clean_run_id, pool=pool)
        if run_row is None:
            raise ContractGateError(
                "browser_verification_run_not_found",
                f"browser verification run not found: {clean_run_id}",
                details={"browser_verification_run_id": clean_run_id},
            )
        return run_row["run_id"], build_browser_verification_evidence(run_row)
    if fallback_evidence is not None:
        if not isinstance(fallback_evidence, Mapping):
            raise ValueError("browser_verification_evidence must be a JSON object")
        return None, dict(fallback_evidence)
    return None, None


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
    """Submit a change package, resolving authoritative browser verification evidence server-side."""
    resolved_run_id, resolved_evidence = await resolve_authoritative_browser_evidence(
        browser_verification_run_id,
        browser_verification_evidence,
        pool=pool,
    )
    return await db_contract_gates.submit_change_package(
        package_id=package_id,
        repo=repo,
        branch=branch,
        head_sha=head_sha,
        changed_paths=changed_paths,
        executed_ci_jobs_count=executed_ci_jobs_count,
        ci_green=ci_green,
        review_clean=review_clean,
        open_review_threads=open_review_threads,
        behaviour_change=behaviour_change,
        security_relevant=security_relevant,
        pr_number=pr_number,
        pr_url=pr_url,
        task_id=task_id,
        work_item_id=work_item_id,
        preapproval_id=preapproval_id,
        browser_verification_run_id=resolved_run_id,
        browser_verification_evidence=resolved_evidence,
        pool=pool,
    )


def _emit_blocked_event(
    broadcaster: Any,
    *,
    package_id: str,
    repo: str,
    gate_decision: str,
    gate_reasons: Sequence[str],
    work_item_id: str | None,
    task_id: str | None,
) -> None:
    if broadcaster is None:
        return
    publish_topic = getattr(broadcaster, "publish_topic", None)
    if not callable(publish_topic):
        return
    payload = {
        "package_id": package_id,
        "repo": repo,
        "gate_decision": gate_decision,
        "gate_reasons": list(gate_reasons),
        "work_item_id": work_item_id,
    }
    try:
        publish_topic("contract_gate.blocked", payload, task_id=task_id or "*")
    except Exception:
        logger.warning("failed to publish contract_gate.blocked SSE event", exc_info=True)


async def _select_preapproval(
    package: Mapping[str, Any],
    *,
    explicit_preapproval_id: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    target_id = explicit_preapproval_id or package.get("preapproval_id")
    if target_id:
        candidate = await db_contract_gates.get_merge_preapproval(str(target_id), pool=pool)
        if candidate is not None and candidate["repo"] == package["repo"]:
            return candidate
        return None
    candidates = await db_contract_gates.list_active_preapprovals_for_repo(
        str(package["repo"]), pool=pool
    )
    branch = str(package.get("branch") or "")
    for item in candidates:
        if branch_matches_pattern(branch, str(item.get("branch_pattern") or "codex/*")):
            return item
    return None


async def evaluate_merge_gate(
    package_id: str,
    *,
    preapproval_id: str | None = None,
    broadcaster: Any = None,
    on_needs_you: NeedsYouHook | None = None,
    pool=None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Load a change package, evaluate hard contract gates, persist decision, and notify."""
    package = await db_contract_gates.get_change_package(package_id, pool=pool)
    if package is None:
        raise ContractGateError("not_found", f"change package not found: {package_id}")

    policy = await get_effective_repo_policy(package["repo"], pool=pool)
    preapproval: dict[str, Any] | None = None
    if policy["policy"] == "preapproved" or preapproval_id or package.get("preapproval_id"):
        preapproval = await _select_preapproval(
            package, explicit_preapproval_id=preapproval_id, pool=pool
        )

    evaluation = evaluate_merge_gate_rules(package, policy, preapproval, now=now)

    exceeded_preapproval_id: str | None = None
    if evaluation.mark_preapproval_exceeded and preapproval is not None:
        updated_pre = await db_contract_gates.update_preapproval_status(
            preapproval["preapproval_id"],
            "exceeded",
            only_if_active=True,
            pool=pool,
        )
        if updated_pre is not None:
            preapproval = updated_pre
            exceeded_preapproval_id = updated_pre["preapproval_id"]

    work_item_id = package.get("work_item_id")
    if evaluation.gate_decision == "needs_you" and on_needs_you is not None:
        try:
            created_wi = await on_needs_you(
                {
                    "source_kind": "contract_gate",
                    "source_ref": package["package_id"],
                    "repo": package["repo"],
                    "branch": package["branch"],
                    "gate_decision": evaluation.gate_decision,
                    "gate_reasons": list(evaluation.gate_reasons),
                    "work_item_id": work_item_id,
                }
            )
            if created_wi:
                work_item_id = created_wi
        except Exception:
            logger.warning("contract gate on_needs_you hook failed", exc_info=True)

    updated_pkg = await db_contract_gates.update_change_package_decision(
        package["package_id"],
        gate_decision=evaluation.gate_decision,
        gate_reasons=evaluation.gate_reasons,
        preapproval_id=preapproval["preapproval_id"] if preapproval is not None else None,
        work_item_id=work_item_id,
        pool=pool,
    )
    assert updated_pkg is not None

    if evaluation.gate_decision in ("needs_you", "blocked"):
        _emit_blocked_event(
            broadcaster,
            package_id=updated_pkg["package_id"],
            repo=updated_pkg["repo"],
            gate_decision=evaluation.gate_decision,
            gate_reasons=evaluation.gate_reasons,
            work_item_id=updated_pkg.get("work_item_id"),
            task_id=updated_pkg.get("task_id"),
        )

    logger.info(
        "contract_gates.merge_evaluation repo=%s policy=%s decision=%s reasons=%s",
        updated_pkg["repo"],
        policy["policy"],
        evaluation.gate_decision,
        list(evaluation.gate_reasons),
    )

    return {
        "gate_decision": evaluation.gate_decision,
        "gate_reasons": list(evaluation.gate_reasons),
        "allowed": evaluation.allowed,
        "package": updated_pkg,
        "policy": policy,
        "preapproval": preapproval,
        "exceeded_preapproval_id": exceeded_preapproval_id,
    }


async def assert_merge_allowed(
    package_id: str,
    *,
    preapproval_id: str | None = None,
    broadcaster: Any = None,
    on_needs_you: NeedsYouHook | None = None,
    pool=None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate merge gate and raise ``ContractGateBlockedError`` unless ``allowed``."""
    result = await evaluate_merge_gate(
        package_id,
        preapproval_id=preapproval_id,
        broadcaster=broadcaster,
        on_needs_you=on_needs_you,
        pool=pool,
        now=now,
    )
    if not result["allowed"]:
        raise ContractGateBlockedError(
            f"merge blocked by contract gate ({result['gate_decision']}): "
            + ", ".join(result["gate_reasons"]),
            details={
                "package_id": package_id,
                "gate_decision": result["gate_decision"],
                "gate_reasons": result["gate_reasons"],
                "work_item_id": result["package"].get("work_item_id"),
                "exceeded_preapproval_id": result["exceeded_preapproval_id"],
            },
        )
    return result


async def mark_package_merged(package_id: str, *, pool=None) -> dict[str, Any]:
    """Mark an allowed package as merged and atomically consume its preapproval if any."""
    package = await db_contract_gates.get_change_package(package_id, pool=pool)
    if package is None:
        raise ContractGateError("not_found", f"change package not found: {package_id}")
    preapproval_id = package.get("preapproval_id")
    if preapproval_id:
        await db_contract_gates.update_preapproval_status(
            preapproval_id,
            "consumed",
            consumed_by_pkg_id=package_id,
            only_if_active=True,
            pool=pool,
        )
    updated = await db_contract_gates.update_change_package_decision(
        package_id,
        gate_decision="merged",
        gate_reasons=package.get("gate_reasons") or (),
        pool=pool,
    )
    assert updated is not None
    return updated


async def record_and_enforce_decision(
    *,
    action_class: str,
    basis_kind: str,
    basis_ref: str = "",
    requested_level: str | None = None,
    manager_id: str = "manager",
    session_key: str | None = None,
    work_item_id: str | None = None,
    payload_summary: Mapping[str, Any] | None = None,
    on_needs_you: NeedsYouHook | None = None,
    pool=None,
) -> dict[str, Any]:
    """Resolve autonomy level, apply no-basis auto-demotion, and record to ``decision_ledger``."""
    resolved_level = requested_level
    if resolved_level is None:
        trust = await db_autonomy.get_trust_policy(manager_id, action_class, pool=pool)
        resolved_level = (
            str(trust["autonomy_level"])
            if trust is not None and trust.get("autonomy_level") in db_contract_gates.VALID_AUTONOMY_LEVELS
            else DEFAULT_AUTONOMY_LEVEL
        )

    enforcement = enforce_decision_policy(resolved_level, basis_kind)

    effective_wi = work_item_id
    if enforcement.outcome == "escalated_needs_you" and on_needs_you is not None:
        try:
            created_wi = await on_needs_you(
                {
                    "source_kind": "contract_gate",
                    "source_ref": f"decision:{action_class}",
                    "manager_id": manager_id,
                    "action_class": action_class,
                    "requested_level": enforcement.requested_level,
                    "level_applied": enforcement.level_applied,
                    "basis_kind": enforcement.basis_kind,
                    "demoted": enforcement.demoted,
                    "demote_reason": enforcement.demote_reason,
                    "work_item_id": effective_wi,
                }
            )
            if created_wi:
                effective_wi = created_wi
        except Exception:
            logger.warning("decision ledger on_needs_you hook failed", exc_info=True)

    record = await db_contract_gates.insert_decision_ledger(
        action_class=action_class,
        requested_level=enforcement.requested_level,
        level_applied=enforcement.level_applied,
        basis_kind=enforcement.basis_kind,
        basis_ref=basis_ref,
        demoted=enforcement.demoted,
        demote_reason=enforcement.demote_reason,
        outcome=enforcement.outcome,
        manager_id=manager_id,
        session_key=session_key,
        work_item_id=effective_wi,
        payload_summary=payload_summary,
        pool=pool,
    )

    if enforcement.demoted:
        logger.info(
            "contract_gates.decision_demoted action_class=%s from=%s to=%s reason=%s",
            action_class,
            enforcement.requested_level,
            enforcement.level_applied,
            enforcement.demote_reason,
        )

    return {
        "decision": record,
        "allowed": enforcement.allowed,
        "escalated_needs_you": enforcement.outcome == "escalated_needs_you",
    }
