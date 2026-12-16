"""Deterministic no-progress spin-loop detection and redacted Advisor escalation briefs.

Detects repeated failing error signatures and stalled/empty diffs across consecutive
attempts without invoking any LLM, then builds a read-only, secret-free consultation
brief for an operator-configured heterogeneous Advisor Agent Profile (RFC 0001).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from .log_redaction import redact, redact_diagnostic, strip_ansi

NoProgressReason = Literal["none", "repeated_error_signature", "repeated_empty_diff"]

_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_TIME_ONLY_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_TEMP_PATH_RE = re.compile(
    r"(?:/private/tmp|/tmp|/var/folders|/private/var/folders)/[^\s:\"'<>)]+",
    re.IGNORECASE,
)
_WIN_TEMP_PATH_RE = re.compile(
    r"[A-Za-z]:\\Users\\[^\\\s]+\\AppData\\Local\\Temp\\[^\s:\"'<>)]+",
    re.IGNORECASE,
)
_LOCAL_HOME_PATH_RE = re.compile(
    r"(?:/Users/[^/\s:\"'<>)]+|/home/[^/\s:\"'<>)]+|[A-Za-z]:\\Users\\[^\\\s:\"'<>)]+)"
)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-f]{4,}\b", re.IGNORECASE)
_LINE_WORD_RE = re.compile(r"\b(?:line|col|column)\s+\d+\b", re.IGNORECASE)
_COLON_LINE_COL_RE = re.compile(r":\d+(?::\d+)?(?=\b|[:\s,)\]]|$)")
_PID_PORT_RE = re.compile(r"\b(?:pid|port)\s*[=:]\s*\d+\b", re.IGNORECASE)
_DIFF_INDEX_LINE_RE = re.compile(r"^index\s+[0-9a-f]+\.\.[0-9a-f]+(?:\s+\d+)?$", re.IGNORECASE)
_WHITESPACE_RE = re.compile(r"\s+")

MAX_BRIEF_ATTEMPTS = 5
MAX_ERROR_EXCERPT_CHARS = 500
MAX_SUMMARY_CHARS = 300
MAX_GOAL_CHARS = 1000


def _sanitize_brief_text(text: str) -> str:
    cleaned = strip_ansi(text or "")
    cleaned = redact_diagnostic(redact(cleaned))
    cleaned = _TEMP_PATH_RE.sub("<temp-path>", cleaned)
    cleaned = _WIN_TEMP_PATH_RE.sub("<temp-path>", cleaned)
    cleaned = _LOCAL_HOME_PATH_RE.sub("<local-home>", cleaned)
    return cleaned.strip()


def normalize_error_text(error_text: str) -> str:
    """Strip volatile tokens (timestamps, line numbers, hex addresses, temp paths) from error text."""
    if not isinstance(error_text, str):
        raise ValueError("error_text must be a string")
    cleaned = strip_ansi(error_text).strip()
    if not cleaned:
        return ""
    cleaned = _ISO_TIMESTAMP_RE.sub("<ts>", cleaned)
    cleaned = _TIME_ONLY_RE.sub("<time>", cleaned)
    cleaned = _UUID_RE.sub("<uuid>", cleaned)
    cleaned = _TEMP_PATH_RE.sub("<tmp>", cleaned)
    cleaned = _WIN_TEMP_PATH_RE.sub("<tmp>", cleaned)
    cleaned = _LOCAL_HOME_PATH_RE.sub("<home>", cleaned)
    cleaned = _HEX_ADDR_RE.sub("<hex>", cleaned)
    cleaned = _LINE_WORD_RE.sub("line <n>", cleaned)
    cleaned = _COLON_LINE_COL_RE.sub(":<n>", cleaned)
    cleaned = _PID_PORT_RE.sub("<proc>", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().lower()
    return cleaned


def normalize_error_signature(error_text: str) -> str:
    """Hash normalized error text to a stable 16-hex signature (empty string when blank)."""
    normalized = normalize_error_text(error_text)
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _compute_diff_signature(diff_text: str) -> str:
    if not isinstance(diff_text, str):
        raise ValueError("diff_text must be a string")
    lines = [
        line.rstrip()
        for line in diff_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if not _DIFF_INDEX_LINE_RE.match(line.strip())
    ]
    canonical = "\n".join(lines).strip()
    if not canonical:
        return ""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def diff_signature(diff_text: str) -> str:
    """Hash normalized diff content to a stable 16-hex signature (empty string when empty)."""
    return _compute_diff_signature(diff_text)


@dataclass(frozen=True)
class AttemptFingerprint:
    """Compact fingerprint of a single worker/verification attempt."""

    attempt_no: int = 1
    passed: bool = False
    error_text: str = ""
    diff_text: str = ""
    error_signature: str | None = None
    diff_signature: str | None = None
    summary: str = ""

    def resolved_error_signature(self) -> str:
        if self.error_signature is not None:
            return self.error_signature.strip()
        return normalize_error_signature(self.error_text)

    def resolved_diff_signature(self) -> str:
        if self.diff_signature is not None:
            return self.diff_signature.strip()
        return _compute_diff_signature(self.diff_text)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, default_attempt_no: int = 1) -> AttemptFingerprint:
        attempt_no = raw.get("attempt_no", default_attempt_no)
        if isinstance(attempt_no, bool) or not isinstance(attempt_no, int) or attempt_no < 1:
            raise ValueError("attempt_no must be an integer >= 1")
        passed = raw.get("passed", False)
        if not isinstance(passed, bool):
            raise ValueError("passed must be a boolean")
        error_text = raw.get("error_text", "")
        if not isinstance(error_text, str):
            raise ValueError("error_text must be a string")
        diff_text = raw.get("diff_text", "")
        if not isinstance(diff_text, str):
            raise ValueError("diff_text must be a string")
        error_sig = raw.get("error_signature")
        if error_sig is not None and not isinstance(error_sig, str):
            raise ValueError("error_signature must be a string or null")
        diff_sig = raw.get("diff_signature")
        if diff_sig is not None and not isinstance(diff_sig, str):
            raise ValueError("diff_signature must be a string or null")
        summary = raw.get("summary", "")
        if not isinstance(summary, str):
            raise ValueError("summary must be a string")
        return cls(
            attempt_no=attempt_no,
            passed=passed,
            error_text=error_text,
            diff_text=diff_text,
            error_signature=error_sig,
            diff_signature=diff_sig,
            summary=summary,
        )


@dataclass(frozen=True)
class NoProgressVerdict:
    """Deterministic spin-loop evaluation verdict."""

    tripped: bool
    reason: NoProgressReason
    consecutive_count: int
    error_signature: str
    diff_signature: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tripped": self.tripped,
            "reason": self.reason,
            "consecutive_count": self.consecutive_count,
            "error_signature": self.error_signature,
            "diff_signature": self.diff_signature,
            "detail": self.detail,
        }


def _coerce_attempts(attempts: Sequence[AttemptFingerprint | Mapping[str, Any]]) -> list[AttemptFingerprint]:
    coerced: list[AttemptFingerprint] = []
    for index, item in enumerate(attempts, start=1):
        if isinstance(item, AttemptFingerprint):
            coerced.append(item)
        elif isinstance(item, Mapping):
            coerced.append(AttemptFingerprint.from_mapping(item, default_attempt_no=index))
        else:
            raise ValueError("each attempt must be an AttemptFingerprint or mapping")
    return coerced


def evaluate_no_progress(
    attempts: Sequence[AttemptFingerprint | Mapping[str, Any]],
    *,
    repeat_threshold: int = 2,
    max_empty_diffs: int = 2,
) -> NoProgressVerdict:
    """Evaluate attempt history for consecutive repeated error signatures or stalled/empty diffs."""
    if isinstance(repeat_threshold, bool) or not isinstance(repeat_threshold, int) or repeat_threshold < 1:
        raise ValueError("repeat_threshold must be an integer >= 1")
    if isinstance(max_empty_diffs, bool) or not isinstance(max_empty_diffs, int) or max_empty_diffs < 1:
        raise ValueError("max_empty_diffs must be an integer >= 1")

    items = _coerce_attempts(attempts)
    if not items:
        return NoProgressVerdict(
            tripped=False,
            reason="none",
            consecutive_count=0,
            error_signature="",
            diff_signature="",
            detail="no attempts recorded",
        )

    latest = items[-1]
    latest_err = latest.resolved_error_signature()
    latest_diff = latest.resolved_diff_signature()

    if latest.passed:
        return NoProgressVerdict(
            tripped=False,
            reason="none",
            consecutive_count=0,
            error_signature=latest_err,
            diff_signature=latest_diff,
            detail="latest attempt passed",
        )

    # Gather trailing consecutive non-passing attempts from the end.
    trailing_failed: list[AttemptFingerprint] = []
    for entry in reversed(items):
        if entry.passed:
            break
        trailing_failed.append(entry)

    # Pattern 1: consecutive identical non-empty normalized error signature.
    same_error_count = 0
    if latest_err:
        for entry in trailing_failed:
            if entry.resolved_error_signature() == latest_err:
                same_error_count += 1
            else:
                break

    if latest_err and same_error_count >= repeat_threshold:
        return NoProgressVerdict(
            tripped=True,
            reason="repeated_error_signature",
            consecutive_count=same_error_count,
            error_signature=latest_err,
            diff_signature=latest_diff,
            detail=(
                f"normalized error signature {latest_err} repeated across "
                f"{same_error_count} consecutive failed attempts (threshold {repeat_threshold})"
            ),
        )

    # Pattern 2: consecutive empty diffs or identical non-progressing diff signatures.
    stalled_diff_count = 0
    for entry in trailing_failed:
        if entry.resolved_diff_signature() == latest_diff:
            stalled_diff_count += 1
        else:
            break

    if stalled_diff_count >= max_empty_diffs:
        kind = "empty diffs" if not latest_diff else f"identical diff signature {latest_diff}"
        return NoProgressVerdict(
            tripped=True,
            reason="repeated_empty_diff",
            consecutive_count=stalled_diff_count,
            error_signature=latest_err,
            diff_signature=latest_diff,
            detail=(
                f"{stalled_diff_count} consecutive failed attempts produced {kind} "
                f"(threshold {max_empty_diffs})"
            ),
        )

    return NoProgressVerdict(
        tripped=False,
        reason="none",
        consecutive_count=max(same_error_count, stalled_diff_count),
        error_signature=latest_err,
        diff_signature=latest_diff,
        detail="attempts still showing progress below escalation thresholds",
    )


class NoProgressTracker:
    """Stateful helper that tracks attempt fingerprints and evaluates no-progress thresholds."""

    def __init__(self, *, repeat_threshold: int = 2, max_empty_diffs: int = 2) -> None:
        if isinstance(repeat_threshold, bool) or not isinstance(repeat_threshold, int) or repeat_threshold < 1:
            raise ValueError("repeat_threshold must be an integer >= 1")
        if isinstance(max_empty_diffs, bool) or not isinstance(max_empty_diffs, int) or max_empty_diffs < 1:
            raise ValueError("max_empty_diffs must be an integer >= 1")
        self._repeat_threshold = repeat_threshold
        self._max_empty_diffs = max_empty_diffs
        self._attempts: list[AttemptFingerprint] = []

    @property
    def attempts(self) -> tuple[AttemptFingerprint, ...]:
        return tuple(self._attempts)

    def reset(self) -> None:
        self._attempts.clear()

    def record(self, attempt: AttemptFingerprint | Mapping[str, Any]) -> NoProgressVerdict:
        entry = (
            attempt
            if isinstance(attempt, AttemptFingerprint)
            else AttemptFingerprint.from_mapping(attempt, default_attempt_no=len(self._attempts) + 1)
        )
        self._attempts.append(entry)
        return self.evaluate()

    def evaluate(self) -> NoProgressVerdict:
        return evaluate_no_progress(
            self._attempts,
            repeat_threshold=self._repeat_threshold,
            max_empty_diffs=self._max_empty_diffs,
        )


def build_advisor_consult_brief(
    task_goal: str,
    attempts: Sequence[AttemptFingerprint | Mapping[str, Any]],
    verdict: NoProgressVerdict,
    advisor_profile_id: str | None = None,
) -> dict[str, Any]:
    """Build a redacted, read-only consultation packet for the configured Advisor profile."""
    items = _coerce_attempts(attempts)
    recent = items[-MAX_BRIEF_ATTEMPTS:]

    redacted_goal = _sanitize_brief_text(task_goal)[:MAX_GOAL_CHARS]
    redacted_detail = _sanitize_brief_text(verdict.detail)

    attempt_summaries: list[dict[str, Any]] = []
    packet_lines = [
        "# Read-Only Advisor Consultation Brief",
        f"- Advisor Profile ID: {advisor_profile_id or '(unconfigured)'}",
        f"- Trigger: {verdict.reason} (consecutive={verdict.consecutive_count})",
        f"- Detail: {redacted_detail}",
        f"- Task Goal: {redacted_goal or '(unspecified)'}",
        "",
        "## Recent Attempts",
    ]

    for entry in recent:
        err_sig = entry.resolved_error_signature()
        d_sig = entry.resolved_diff_signature()
        err_excerpt = _sanitize_brief_text(entry.error_text)[:MAX_ERROR_EXCERPT_CHARS]
        summary = _sanitize_brief_text(entry.summary)[:MAX_SUMMARY_CHARS]
        attempt_summaries.append(
            {
                "attempt_no": entry.attempt_no,
                "passed": entry.passed,
                "error_signature": err_sig,
                "diff_signature": d_sig,
                "error_excerpt": err_excerpt,
                "summary": summary,
            }
        )
        packet_lines.append(
            f"- Attempt #{entry.attempt_no} (passed={entry.passed}, "
            f"error_sig={err_sig or 'none'}, diff_sig={d_sig or 'empty'}): "
            f"{summary or err_excerpt or 'no output'}"
        )

    packet_lines.extend(
        [
            "",
            "## Requested Read-Only Guidance",
            "Identify the root cause of the stall and suggest a concrete next diagnostic or fix strategy without modifying files.",
        ]
    )

    return {
        "read_only": True,
        "advisor_profile_id": advisor_profile_id,
        "task_goal": redacted_goal,
        "trigger_reason": verdict.reason,
        "consecutive_count": verdict.consecutive_count,
        "error_signature": verdict.error_signature,
        "diff_signature": verdict.diff_signature,
        "detail": redacted_detail,
        "attempt_summaries": attempt_summaries,
        "prompt_packet": "\n".join(packet_lines),
    }
