"""1-click failure-to-eval regression flywheel with local redacted storage.

Captures failed or corrected turns, task rework, and incident lessons as
redacted local regression cases under ``<runtime_root>/.local/eval_flywheel/``
and runs deterministic regex/substring contract smoke suites with zero LLM cost.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from . import file_io
from .log_redaction import redact, redact_diagnostic, strip_ansi

SourceKind = Literal["correction", "task_rework", "incident", "routing_circuit_break"]
VALID_SOURCE_KINDS: tuple[SourceKind, ...] = (
    "correction",
    "task_rework",
    "incident",
    "routing_circuit_break",
)
TargetMode = Literal["local_only", "repo_evals"]
VALID_TARGET_MODES: tuple[TargetMode, ...] = ("local_only", "repo_evals")
REPO_FLYWHEEL_REL_DIR = Path("evals") / "prompt_regression" / "flywheel_cases"

FLYWHEEL_REL_DIR = Path(".local") / "eval_flywheel"
DEFAULT_LIST_LIMIT = 100
MAX_LIST_LIMIT = 500
MAX_PATTERNS_PER_LIST = 50
MAX_PATTERN_CHARS = 500
MAX_TITLE_CHARS = 200
MAX_SOURCE_REF_CHARS = 256
MAX_PROMPT_EXCERPT_CHARS = 8000

_CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LOCAL_ABS_PATH_RE = re.compile(
    r"(?:/Users/[^/\s\"'<>)\]]+(?:/[^\s\"'<>)\]]*)?"
    r"|/home/[^/\s\"'<>)\]]+(?:/[^\s\"'<>)\]]*)?"
    r"|/private/tmp/[^\s\"'<>)\]]*"
    r"|/tmp/[^\s\"'<>)\]]*"
    r"|/private/var/folders/[^\s\"'<>)\]]*"
    r"|/var/folders/[^\s\"'<>)\]]*"
    r"|[A-Za-z]:\\Users\\[^\\\s\"'<>)\]]+(?:\\[^\s\"'<>)\]]*)?)"
)
_HAS_REGEX_OPERATOR_RE = re.compile(r"(?:\\[dDwWsSbB]|\.\*|\.\+|\(\?:|\|(?=\S)|\^|\$)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_INTERNAL_DOMAIN_RE = re.compile(
    r"\b(?:https?://)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:internal|corp|intranet|lan|localdomain)\b(?:/[^\s\"'<>)\]]*)?",
    re.IGNORECASE,
)
_EXTRA_SECRET_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|Cookie:\s*[^\r\n;]{4,}"
    r"|Set-Cookie:\s*[^\r\n;]{4,}"
    r"|-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END\s+[A-Z0-9 ]*PRIVATE KEY-----"
    r"|-----BEGIN\s+[A-Z0-9 ]*PRIVATE KEY-----"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16}|looper_dev_[A-Za-z0-9_-]{8,})\b)",
    re.IGNORECASE,
)

# Public-repo privacy gate patterns used both before writing repo_evals exports and by CI.
PRIVACY_VIOLATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("local_abs_path", _LOCAL_ABS_PATH_RE),
    ("bearer_or_secret", _EXTRA_SECRET_RE),
    ("email_address", _EMAIL_RE),
    ("internal_domain", _INTERNAL_DOMAIN_RE),
)


class EvalFlywheelError(ValueError):
    """Base validation or storage error for eval flywheel operations."""


class RedactionFailedError(EvalFlywheelError):
    """Raised fail-closed when redacted export content still matches a privacy red-line pattern."""


class CaseNotFoundError(EvalFlywheelError):
    """Raised when a requested eval flywheel case ID does not exist."""


def _sanitize_text(text: str) -> str:
    cleaned = strip_ansi(text)
    cleaned = redact_diagnostic(redact(cleaned))
    cleaned = _LOCAL_ABS_PATH_RE.sub("<local-path>", cleaned)
    return cleaned


def deep_sanitize_text(text: str) -> str:
    """Multi-stage redaction pipeline for task/circuit-break exports."""
    cleaned = _sanitize_text(text)
    cleaned = _EXTRA_SECRET_RE.sub("<redacted-secret>", cleaned)
    cleaned = _EMAIL_RE.sub("<redacted-email>", cleaned)
    cleaned = _INTERNAL_DOMAIN_RE.sub("<redacted-internal-host>", cleaned)
    return cleaned


def scan_privacy_violations(text: str) -> list[str]:
    """Return rule names for any public-repo privacy red-line pattern still present in ``text``."""
    violations: list[str] = []
    for label, pattern in PRIVACY_VIOLATION_PATTERNS:
        if pattern.search(text):
            violations.append(label)
    return violations


def assert_public_safe_payload(payload: Mapping[str, Any]) -> str:
    """Serialize ``payload`` deterministically and fail-closed if any privacy pattern remains.

    Returns the sha256 hex digest of the canonical redacted JSON.
    """
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    violations = scan_privacy_violations(serialized)
    if violations:
        raise RedactionFailedError(
            f"redaction_failed: payload still matches privacy rules: {', '.join(violations)}"
        )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _validate_case_id(raw: str | None) -> str:
    if raw is None or not str(raw).strip():
        return f"case-{uuid.uuid4().hex[:12]}"
    if not isinstance(raw, str):
        raise EvalFlywheelError("case_id must be a string")
    cleaned = raw.strip().lower()
    if not _CASE_ID_RE.match(cleaned) or ".." in cleaned:
        raise EvalFlywheelError(
            "case_id must match ^[a-z0-9][a-z0-9._-]{0,63}$ and contain no '..'"
        )
    return cleaned


def _validate_slug(raw: str | None) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise EvalFlywheelError("target_playbook_slug must be a string or null")
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not _SLUG_RE.match(cleaned):
        raise EvalFlywheelError(
            "target_playbook_slug must match ^[a-z0-9][a-z0-9._-]{0,63}$"
        )
    return cleaned


def _validate_pattern_list(patterns: Sequence[str] | None, field: str) -> list[str]:
    if patterns is None:
        return []
    if isinstance(patterns, (str, bytes)):
        raise EvalFlywheelError(f"{field} must be a list of strings")
    result: list[str] = []
    for item in patterns:
        if not isinstance(item, str):
            raise EvalFlywheelError(f"{field} entries must be strings")
        sanitized = _sanitize_text(item).strip()
        if not sanitized:
            raise EvalFlywheelError(f"{field} entries must be non-empty strings")
        if len(sanitized) > MAX_PATTERN_CHARS:
            raise EvalFlywheelError(f"{field} entry exceeds maximum length of {MAX_PATTERN_CHARS}")
        if sanitized.startswith("re:"):
            expr = sanitized[3:]
            if not expr:
                raise EvalFlywheelError(f"{field} regex pattern after 're:' must be non-empty")
            try:
                re.compile(expr)
            except re.error as exc:
                raise EvalFlywheelError(f"invalid regex in {field}: {exc}") from exc
        result.append(sanitized)
    if len(result) > MAX_PATTERNS_PER_LIST:
        raise EvalFlywheelError(f"{field} may contain at most {MAX_PATTERNS_PER_LIST} entries")
    return result


@dataclass(frozen=True)
class EvalFlywheelCase:
    """Redacted local regression case captured from a failure, rework, or incident."""

    case_id: str
    title: str
    source_kind: SourceKind
    source_ref: str
    prompt_excerpt: str
    expected_patterns: list[str]
    forbidden_patterns: list[str]
    target_playbook_slug: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "title": self.title,
            "source_kind": self.source_kind,
            "source_ref": self.source_ref,
            "prompt_excerpt": self.prompt_excerpt,
            "expected_patterns": list(self.expected_patterns),
            "forbidden_patterns": list(self.forbidden_patterns),
            "target_playbook_slug": self.target_playbook_slug,
            "created_at": self.created_at,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> EvalFlywheelCase:
        case_id = _validate_case_id(raw.get("case_id"))
        title_raw = raw.get("title")
        if not isinstance(title_raw, str) or not title_raw.strip():
            raise EvalFlywheelError("title must be a non-empty string")
        title = _sanitize_text(title_raw).strip()[:MAX_TITLE_CHARS]

        source_kind_raw = raw.get("source_kind")
        if source_kind_raw not in VALID_SOURCE_KINDS:
            raise EvalFlywheelError(
                f"source_kind must be one of: {', '.join(VALID_SOURCE_KINDS)}"
            )

        source_ref_raw = raw.get("source_ref", "")
        if not isinstance(source_ref_raw, str):
            raise EvalFlywheelError("source_ref must be a string")
        source_ref = _sanitize_text(source_ref_raw).strip()[:MAX_SOURCE_REF_CHARS]

        prompt_raw = raw.get("prompt_excerpt")
        if not isinstance(prompt_raw, str) or not prompt_raw.strip():
            raise EvalFlywheelError("prompt_excerpt must be a non-empty string")
        prompt_excerpt = _sanitize_text(prompt_raw).strip()[:MAX_PROMPT_EXCERPT_CHARS]

        expected_patterns = _validate_pattern_list(raw.get("expected_patterns"), "expected_patterns")
        forbidden_patterns = _validate_pattern_list(raw.get("forbidden_patterns"), "forbidden_patterns")
        if not expected_patterns and not forbidden_patterns:
            raise EvalFlywheelError(
                "at least one expected_patterns or forbidden_patterns entry is required"
            )

        target_playbook_slug = _validate_slug(raw.get("target_playbook_slug"))
        created_at_raw = raw.get("created_at")
        if isinstance(created_at_raw, str) and created_at_raw.strip():
            created_at = created_at_raw.strip()
        else:
            created_at = datetime.now(timezone.utc).isoformat()

        return cls(
            case_id=case_id,
            title=title,
            source_kind=source_kind_raw,
            source_ref=source_ref,
            prompt_excerpt=prompt_excerpt,
            expected_patterns=expected_patterns,
            forbidden_patterns=forbidden_patterns,
            target_playbook_slug=target_playbook_slug,
            created_at=created_at,
        )


def _prepare_case_write_path(runtime_root: Path, case_id: str) -> Path:
    root = runtime_root.resolve()
    local_dir = root / ".local"
    if local_dir.is_symlink():
        raise EvalFlywheelError("refusing symlink for .local storage directory")
    local_dir.mkdir(parents=True, exist_ok=True)

    cases_dir = local_dir / "eval_flywheel"
    if cases_dir.is_symlink():
        raise EvalFlywheelError("refusing symlink for eval_flywheel storage directory")
    cases_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cases_dir, 0o700)

    resolved_cases_dir = cases_dir.resolve()
    target = resolved_cases_dir / f"{case_id}.json"
    if target.is_symlink():
        raise EvalFlywheelError(f"refusing symlink target for case {case_id}")
    if target.resolve(strict=False).parent != resolved_cases_dir:
        raise EvalFlywheelError(f"case path escapes eval_flywheel directory: {case_id}")
    return target


def _list_case_paths(runtime_root: Path) -> list[Path]:
    root = runtime_root.resolve()
    local_dir = root / ".local"
    cases_dir = local_dir / "eval_flywheel"
    if local_dir.is_symlink() or cases_dir.is_symlink() or not cases_dir.is_dir():
        return []
    resolved_dir = cases_dir.resolve()
    paths: list[Path] = []
    for entry in sorted(resolved_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
            continue
        if not _CASE_ID_RE.match(entry.stem):
            continue
        if entry.resolve().parent != resolved_dir:
            continue
        paths.append(entry)
    return paths


def _pattern_matches(pattern: str, candidate: str) -> bool:
    if pattern.startswith("re:"):
        return re.search(pattern[3:], candidate) is not None
    if pattern in candidate:
        return True
    if _HAS_REGEX_OPERATOR_RE.search(pattern):
        try:
            return re.search(pattern, candidate) is not None
        except re.error:
            return False
    return False


async def capture_case(
    runtime_root: str | Path,
    *,
    title: str,
    source_kind: str,
    source_ref: str = "",
    prompt_excerpt: str,
    expected_patterns: Sequence[str] = (),
    forbidden_patterns: Sequence[str] = (),
    target_playbook_slug: str | None = None,
    case_id: str | None = None,
) -> EvalFlywheelCase:
    """Redact and atomically persist a local regression case under ``<runtime_root>/.local/eval_flywheel/``."""
    case = EvalFlywheelCase.from_mapping(
        {
            "case_id": case_id,
            "title": title,
            "source_kind": source_kind,
            "source_ref": source_ref,
            "prompt_excerpt": prompt_excerpt,
            "expected_patterns": list(expected_patterns),
            "forbidden_patterns": list(forbidden_patterns),
            "target_playbook_slug": target_playbook_slug,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    target = await file_io.run(_prepare_case_write_path, Path(runtime_root), case.case_id)
    await file_io.write_json_atomic(target, case.to_dict(), indent=2, mode=0o600, parents=False)
    return case


async def list_cases(runtime_root: str | Path, *, limit: int = DEFAULT_LIST_LIMIT) -> list[EvalFlywheelCase]:
    """List captured regression cases ordered newest-first, bounded by ``limit``."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_LIST_LIMIT:
        raise EvalFlywheelError(f"limit must be an integer between 1 and {MAX_LIST_LIMIT}")
    paths = await file_io.run(_list_case_paths, Path(runtime_root))
    cases: list[EvalFlywheelCase] = []
    for path in paths:
        try:
            payload = await file_io.read_json(path)
        except (OSError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        try:
            cases.append(EvalFlywheelCase.from_mapping(payload))
        except EvalFlywheelError:
            continue
    cases.sort(key=lambda item: (item.created_at, item.case_id), reverse=True)
    return cases[:limit]


def _resolve_candidate_text(
    case: EvalFlywheelCase,
    candidate_texts: Mapping[str, str],
) -> str | None:
    if case.case_id in candidate_texts:
        return candidate_texts[case.case_id]
    if case.target_playbook_slug and case.target_playbook_slug in candidate_texts:
        return candidate_texts[case.target_playbook_slug]
    if "default" in candidate_texts:
        return candidate_texts["default"]
    if "*" in candidate_texts:
        return candidate_texts["*"]
    return None


async def run_smoke_suite(
    runtime_root: str | Path,
    *,
    candidate_texts: Mapping[str, str],
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run deterministic regex/substring assertions for captured cases with zero LLM cost."""
    if not isinstance(candidate_texts, Mapping):
        raise EvalFlywheelError("candidate_texts must be a mapping of keys to candidate output strings")
    for key, value in candidate_texts.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise EvalFlywheelError("candidate_texts keys and values must be strings")

    all_cases = await list_cases(runtime_root, limit=MAX_LIST_LIMIT)
    if case_ids is not None:
        if isinstance(case_ids, (str, bytes)):
            raise EvalFlywheelError("case_ids must be a list of case IDs")
        wanted: list[str] = []
        for raw_id in case_ids:
            validated = _validate_case_id(raw_id)
            if validated not in wanted:
                wanted.append(validated)
        by_id = {case.case_id: case for case in all_cases}
        missing = [cid for cid in wanted if cid not in by_id]
        if missing:
            raise CaseNotFoundError(f"unknown eval flywheel case id(s): {', '.join(missing)}")
        selected = [by_id[cid] for cid in wanted]
    else:
        selected = all_cases

    results: list[dict[str, Any]] = []
    passed_count = 0
    for case in selected:
        candidate = _resolve_candidate_text(case, candidate_texts)
        if candidate is None:
            missing_expected = list(case.expected_patterns)
            matched_forbidden: list[str] = []
            case_passed = False
        else:
            missing_expected = [
                pattern for pattern in case.expected_patterns if not _pattern_matches(pattern, candidate)
            ]
            matched_forbidden = [
                pattern for pattern in case.forbidden_patterns if _pattern_matches(pattern, candidate)
            ]
            case_passed = not missing_expected and not matched_forbidden

        if case_passed:
            passed_count += 1
        results.append(
            {
                "case_id": case.case_id,
                "title": case.title,
                "target_playbook_slug": case.target_playbook_slug,
                "passed": case_passed,
                "missing_candidate": candidate is None,
                "missing_expected": missing_expected,
                "matched_forbidden": matched_forbidden,
            }
        )

    total = len(results)
    failed_count = total - passed_count
    pass_rate = round(passed_count / total, 4) if total else 1.0
    return {
        "total": total,
        "passed": passed_count,
        "failed": failed_count,
        "pass_rate": pass_rate,
        "results": results,
    }


def _write_repo_case_nofollow_sync(repo_root: Path, case_id: str, payload: Mapping[str, Any]) -> Path:
    """Write a redacted case JSON under ``<repo_root>/evals/prompt_regression/flywheel_cases/`` with O_NOFOLLOW."""
    root = repo_root.resolve()
    if not root.is_dir():
        raise EvalFlywheelError("repo_root does not exist or is not a directory")
    current = root
    for part in REPO_FLYWHEEL_REL_DIR.parts:
        nxt = current / part
        if nxt.is_symlink():
            raise EvalFlywheelError(f"refusing symlink in repo evals path: {part}")
        if not nxt.exists():
            nxt.mkdir(parents=False, exist_ok=True)
        current = nxt
    resolved_dir = current.resolve()
    try:
        resolved_dir.relative_to(root)
    except ValueError as exc:
        raise EvalFlywheelError("repo evals directory escapes repo_root") from exc

    target = resolved_dir / f"{case_id}.json"
    if target.is_symlink():
        raise EvalFlywheelError(f"refusing symlink target for repo eval case {case_id}")
    if target.resolve(strict=False).parent != resolved_dir:
        raise EvalFlywheelError(f"repo eval case path escapes flywheel_cases directory: {case_id}")

    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(target, flags, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
    except BaseException:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _build_task_excerpt(ctx: Mapping[str, Any]) -> tuple[str, str, list[str], list[str]]:
    task_id = str(ctx.get("task_id") or "")
    status = str(ctx.get("status") or "unknown")
    req = deep_sanitize_text(str(ctx.get("requirement") or "")).strip()[:600]
    err = deep_sanitize_text(str(ctx.get("error") or "")).strip()[:400]
    summary = deep_sanitize_text(str(ctx.get("result_summary") or "")).strip()[:400]
    attempts = list(ctx.get("attempts") or ())
    rework_lines: list[str] = []
    failure_kinds: list[str] = []
    for att in attempts:
        attempt_no = int(att.get("attempt") or 1)
        fkind = att.get("failure_kind")
        if attempt_no >= 2 or fkind or att.get("decision") in {"retry", "fail", "replan"}:
            rework_lines.append(
                f"- step={att.get('step_key')} attempt={attempt_no} trigger={att.get('trigger')} "
                f"run={att.get('run_outcome')} review={att.get('review_outcome')} "
                f"decision={att.get('decision')} failure={fkind or 'none'}"
            )
        if fkind and str(fkind) not in failure_kinds:
            failure_kinds.append(str(fkind))

    lines = [
        f"Task: {task_id} (status={status})",
        f"Goal: {req or '(empty)'}",
    ]
    if err:
        lines.append(f"Error: {err}")
    if summary:
        lines.append(f"Summary: {summary}")
    if rework_lines:
        lines.append("Rework / Failed Attempts:")
        lines.extend(rework_lines[:12])

    excerpt = deep_sanitize_text("\n".join(lines))[:MAX_PROMPT_EXCERPT_CHARS]
    title = deep_sanitize_text(f"Task rework regression ({task_id}): {req[:80] or status}")[:MAX_TITLE_CHARS]
    default_expected = ["verify"]
    default_forbidden = [f"failure_kind={failure_kinds[0]}"] if failure_kinds else ["Unhandled exception"]
    return title, excerpt, default_expected, default_forbidden


def _build_circuit_break_excerpt(cb: Mapping[str, Any]) -> tuple[str, str, list[str], list[str]]:
    break_id = str(cb.get("break_id") or "")
    reason = str(cb.get("trigger_reason") or "retry_rate_regression")
    project_id = str(cb.get("project_id") or "__global__")
    use_id = str(cb.get("use_id") or "worker")
    from_prof = str(cb.get("from_profile_id") or "")
    fb_prof = str(cb.get("fallback_profile_id") or "")
    sample_tasks = list(cb.get("sample_task_ids") or ())

    lines = [
        f"Circuit Break: {break_id} (project={project_id}, use={use_id})",
        f"Trigger: {reason} (from={from_prof} -> fallback={fb_prof})",
        f"Retry rate: routed={cb.get('routed_retry_rate')} vs baseline={cb.get('baseline_retry_rate')}",
        f"Mean cost USD: routed={cb.get('routed_mean_cost_usd')} vs baseline={cb.get('baseline_mean_cost_usd')}",
        f"Sample size: {cb.get('sample_size')}; sample tasks: {', '.join(sample_tasks[:5]) or 'none'}",
    ]
    excerpt = deep_sanitize_text("\n".join(lines))[:MAX_PROMPT_EXCERPT_CHARS]
    title = deep_sanitize_text(f"Routing circuit break ({reason}) for {use_id}")[:MAX_TITLE_CHARS]
    default_expected = ["fallback"]
    default_forbidden = [reason]
    return title, excerpt, default_expected, default_forbidden


async def export_task_case(
    runtime_root: str | Path,
    *,
    task_id: str | None = None,
    circuit_break_id: str | None = None,
    target_mode: str = "local_only",
    title: str | None = None,
    expected_patterns: Sequence[str] | None = None,
    forbidden_patterns: Sequence[str] | None = None,
    target_playbook_slug: str | None = None,
    contract_target: str | None = None,
    case_id: str | None = None,
    repo_root: str | Path | None = None,
    created_by: str = "operator",
    pool: Any = None,
) -> dict[str, Any]:
    """Extract, redact, persist, and ledger a failed/reworked task or circuit-break sample as an eval case."""
    from ..db import intelligence_loop as db_il

    clean_task_id = task_id.strip() if isinstance(task_id, str) and task_id.strip() else None
    clean_cb_id = circuit_break_id.strip() if isinstance(circuit_break_id, str) and circuit_break_id.strip() else None
    if not clean_task_id and not clean_cb_id:
        raise EvalFlywheelError("either task_id or circuit_break_id is required")
    if target_mode not in VALID_TARGET_MODES:
        raise EvalFlywheelError(f"target_mode must be one of: {', '.join(VALID_TARGET_MODES)}")
    if target_mode == "repo_evals" and repo_root is None:
        raise EvalFlywheelError("repo_root must be configured when target_mode is 'repo_evals'")

    source_kind: SourceKind
    source_ref: str
    linked_task_id: str | None = clean_task_id

    if clean_cb_id:
        cb = await db_il.fetch_circuit_break_context(clean_cb_id, pool=pool)
        if cb is None:
            raise CaseNotFoundError(f"unknown routing circuit break id: {clean_cb_id}")
        auto_title, excerpt, auto_expected, auto_forbidden = _build_circuit_break_excerpt(cb)
        source_kind = "routing_circuit_break"
        source_ref = clean_cb_id
        if linked_task_id is None and cb.get("sample_task_ids"):
            linked_task_id = str(cb["sample_task_ids"][0])
    else:
        assert clean_task_id is not None
        ctx = await db_il.fetch_task_failure_context(clean_task_id, pool=pool)
        if ctx is None:
            raise CaseNotFoundError(f"unknown task id: {clean_task_id}")
        auto_title, excerpt, auto_expected, auto_forbidden = _build_task_excerpt(ctx)
        source_kind = "task_rework"
        source_ref = clean_task_id

    final_title = deep_sanitize_text(title).strip()[:MAX_TITLE_CHARS] if title and title.strip() else auto_title
    final_expected = (
        [deep_sanitize_text(p) for p in expected_patterns]
        if expected_patterns is not None
        else auto_expected
    )
    final_forbidden = (
        [deep_sanitize_text(p) for p in forbidden_patterns]
        if forbidden_patterns is not None
        else auto_forbidden
    )
    if not final_expected and not final_forbidden:
        final_expected = auto_expected

    case = EvalFlywheelCase.from_mapping(
        {
            "case_id": case_id,
            "title": final_title,
            "source_kind": source_kind,
            "source_ref": source_ref,
            "prompt_excerpt": excerpt,
            "expected_patterns": final_expected,
            "forbidden_patterns": final_forbidden,
            "target_playbook_slug": target_playbook_slug,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    case_dict = case.to_dict()
    if contract_target is not None and str(contract_target).strip():
        case_dict["contract_target"] = deep_sanitize_text(str(contract_target)).strip()[:128]
    redaction_sha = assert_public_safe_payload(case_dict)

    local_target = await file_io.run(_prepare_case_write_path, Path(runtime_root), case.case_id)
    await file_io.write_json_atomic(local_target, case.to_dict(), indent=2, mode=0o600, parents=False)

    export_path = str(FLYWHEEL_REL_DIR / f"{case.case_id}.json")
    if target_mode == "repo_evals":
        if repo_root is None:
            raise EvalFlywheelError("repo_root must be configured when target_mode is 'repo_evals'")
        repo_payload = {**case_dict, "redaction_sha256": redaction_sha}
        assert_public_safe_payload(repo_payload)
        await file_io.run(_write_repo_case_nofollow_sync, Path(repo_root), case.case_id, repo_payload)
        export_path = str(REPO_FLYWHEEL_REL_DIR / f"{case.case_id}.json")

    ledger = await db_il.record_eval_flywheel_export(
        case_id=case.case_id,
        source_kind=source_kind,
        source_ref=source_ref,
        task_id=linked_task_id,
        target_mode=target_mode,
        export_path=export_path,
        redaction_sha256=redaction_sha,
        ci_gate_status="passed" if target_mode == "repo_evals" else "pending",
        created_by=created_by,
        circuit_break_id=clean_cb_id,
        pool=pool,
    )
    return {
        "case": case.to_dict(),
        "export": ledger,
    }
