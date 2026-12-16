"""1-click failure-to-eval regression flywheel with local redacted storage.

Captures failed or corrected turns, task rework, and incident lessons as
redacted local regression cases under ``<runtime_root>/.local/eval_flywheel/``
and runs deterministic regex/substring contract smoke suites with zero LLM cost.
"""

from __future__ import annotations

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

SourceKind = Literal["correction", "task_rework", "incident"]
VALID_SOURCE_KINDS: tuple[SourceKind, ...] = ("correction", "task_rework", "incident")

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


class EvalFlywheelError(ValueError):
    """Base validation or storage error for eval flywheel operations."""


class CaseNotFoundError(EvalFlywheelError):
    """Raised when a requested eval flywheel case ID does not exist."""


def _sanitize_text(text: str) -> str:
    cleaned = strip_ansi(text)
    cleaned = redact_diagnostic(redact(cleaned))
    cleaned = _LOCAL_ABS_PATH_RE.sub("<local-path>", cleaned)
    return cleaned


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
