"""Native multi-profile cross-review deduplication, consensus synthesis, and preset storage.

Orchestrates findings from multiple configured Agent Profiles without hardcoding
model names or runtimes (RFC 0001). All reviewers and optional arbiters are
referenced strictly by configured Agent Profile IDs.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

import asyncpg

from ..db import profile_registry as db_profiles
from ..db import system_settings

PRESETS_SETTING_KEY = "cross_review.presets"
MIN_PRESET_REVIEWERS = 2
MAX_PRESET_REVIEWERS = 4
DEFAULT_LINE_TOLERANCE = 3
MAX_LINE_TOLERANCE = 20
_PRESET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HEAD_SHA_RE = re.compile(r"^[A-Za-z0-9._:/-]{4,64}$")


class ReviewSeverity(str, Enum):
    """Typed severity levels ordered from highest to lowest impact."""

    BLOCKING = "blocking"
    ADVISORY = "advisory"
    NIT = "nit"


SEVERITY_ORDER: tuple[ReviewSeverity, ...] = (
    ReviewSeverity.BLOCKING,
    ReviewSeverity.ADVISORY,
    ReviewSeverity.NIT,
)
_SEVERITY_RANK: dict[ReviewSeverity, int] = {
    sev: idx for idx, sev in enumerate(SEVERITY_ORDER)
}


class ConsensusTier(str, Enum):
    """Reviewer agreement tier for a deduplicated finding."""

    UNANIMOUS = "unanimous"
    MAJORITY = "majority"
    SINGLE = "single"


class ReviewVerdict(str, Enum):
    """Synthesized cross-review verdict bound to a specific ``head_sha``."""

    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    NEEDS_HUMAN = "needs_human"


class CrossReviewError(ValueError):
    """Base validation/domain error for cross-review operations."""


class UnknownProfileError(CrossReviewError):
    """Raised when a preset references one or more unconfigured Agent Profile IDs."""

    def __init__(self, missing_profile_ids: Sequence[str]) -> None:
        self.missing_profile_ids = tuple(missing_profile_ids)
        joined = ", ".join(self.missing_profile_ids)
        super().__init__(f"unknown agent profile id(s): {joined}")


class HeadShaDriftError(CrossReviewError):
    """Raised when findings were evaluated against a different HEAD SHA than expected."""

    def __init__(self, expected_head_sha: str, actual_head_sha: str) -> None:
        self.expected_head_sha = expected_head_sha
        self.actual_head_sha = actual_head_sha
        super().__init__(
            f"head_sha mismatch: expected {expected_head_sha!r}, got {actual_head_sha!r}"
        )


class PresetConflictError(CrossReviewError):
    """Raised when saving a preset conflicts with another preset's unique name."""


class PresetNotFoundError(CrossReviewError):
    """Raised when a referenced cross-review preset does not exist."""


def _require_non_empty_str(value: Any, field: str, *, max_length: int = 4096) -> str:
    if not isinstance(value, str):
        raise CrossReviewError(f"{field} must be a non-empty string")
    cleaned = value.strip()
    if not cleaned:
        raise CrossReviewError(f"{field} must be a non-empty string")
    if len(cleaned) > max_length:
        raise CrossReviewError(f"{field} exceeds maximum length of {max_length}")
    return cleaned


def _require_positive_int(value: Any, field: str, *, minimum: int = 1, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CrossReviewError(f"{field} must be an integer")
    if value < minimum:
        raise CrossReviewError(f"{field} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise CrossReviewError(f"{field} must be <= {maximum}")
    return value


def normalize_path(raw: str) -> str:
    """Normalize a repository-relative file path to canonical POSIX form."""
    if not isinstance(raw, str):
        raise CrossReviewError("finding path must be a non-empty string")
    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        raise CrossReviewError("finding path must be a non-empty string")
    normalized = posixpath.normpath(cleaned)
    if normalized in ("", ".") or normalized == ".." or normalized.startswith("../"):
        raise CrossReviewError(f"invalid finding path: {raw!r}")
    return normalized


def normalize_category(raw: str) -> str:
    """Normalize a finding category for deterministic matching."""
    cleaned = _require_non_empty_str(raw, "category", max_length=64)
    return re.sub(r"\s+", "_", cleaned.lower())


def normalize_head_sha(raw: str, *, field: str = "head_sha") -> str:
    """Validate and trim a commit SHA or fingerprint bound to a review round."""
    cleaned = _require_non_empty_str(raw, field, max_length=64)
    if not _HEAD_SHA_RE.match(cleaned):
        raise CrossReviewError(f"{field} must be a valid commit SHA (4-64 non-whitespace characters)")
    return cleaned


def parse_severity(raw: str | ReviewSeverity) -> ReviewSeverity:
    if isinstance(raw, ReviewSeverity):
        return raw
    if not isinstance(raw, str):
        raise CrossReviewError("severity must be one of: blocking, advisory, nit")
    try:
        return ReviewSeverity(raw.strip().lower())
    except ValueError as exc:
        raise CrossReviewError(
            f"invalid severity {raw!r}; expected one of: blocking, advisory, nit"
        ) from exc


@dataclass(frozen=True)
class ReviewFinding:
    """A single structured finding reported by one configured reviewer Agent Profile."""

    reviewer_profile_id: str
    path: str
    line_start: int
    line_end: int
    severity: ReviewSeverity
    category: str
    summary: str
    suggestion: str = ""

    def __post_init__(self) -> None:
        reviewer_id = _require_non_empty_str(self.reviewer_profile_id, "reviewer_profile_id", max_length=128)
        path = normalize_path(self.path)
        line_start = _require_positive_int(self.line_start, "line_start", minimum=1)
        line_end = _require_positive_int(self.line_end, "line_end", minimum=1)
        if line_end < line_start:
            raise CrossReviewError(
                f"line_end ({line_end}) must be >= line_start ({line_start})"
            )
        severity = parse_severity(self.severity)
        category = normalize_category(self.category)
        summary = _require_non_empty_str(self.summary, "summary", max_length=4000)
        if not isinstance(self.suggestion, str):
            raise CrossReviewError("suggestion must be a string")
        suggestion = self.suggestion.strip()
        if len(suggestion) > 4000:
            raise CrossReviewError("suggestion exceeds maximum length of 4000")

        object.__setattr__(self, "reviewer_profile_id", reviewer_id)
        object.__setattr__(self, "path", path)
        object.__setattr__(self, "line_start", line_start)
        object.__setattr__(self, "line_end", line_end)
        object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "category", category)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "suggestion", suggestion)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ReviewFinding:
        if not isinstance(raw, Mapping):
            raise CrossReviewError("finding must be an object")
        line_start = raw.get("line_start")
        line_end = raw.get("line_end", line_start)
        return cls(
            reviewer_profile_id=raw.get("reviewer_profile_id", ""),
            path=raw.get("path", ""),
            line_start=line_start,
            line_end=line_end,
            severity=raw.get("severity", ""),
            category=raw.get("category", ""),
            summary=raw.get("summary", ""),
            suggestion=raw.get("suggestion", "") or "",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reviewer_profile_id": self.reviewer_profile_id,
            "path": self.path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "severity": self.severity.value,
            "category": self.category,
            "summary": self.summary,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class CrossReviewPreset:
    """Named multi-profile cross-review preset referencing configured Agent Profile IDs."""

    id: str
    name: str
    reviewer_profile_ids: tuple[str, ...]
    arbiter_profile_id: str | None = None
    min_blocking_consensus: int = 1
    require_head_sha_match: bool = True

    def __post_init__(self) -> None:
        preset_id = _require_non_empty_str(self.id, "id", max_length=64)
        if not _PRESET_ID_RE.match(preset_id):
            raise CrossReviewError(
                "preset id must match ^[a-z0-9][a-z0-9._-]{0,63}$"
            )
        name = _require_non_empty_str(self.name, "name", max_length=120)
        if isinstance(self.reviewer_profile_ids, (str, bytes)) or not isinstance(
            self.reviewer_profile_ids, Sequence
        ):
            raise CrossReviewError("reviewer_profile_ids must be a list of profile IDs")
        reviewers: list[str] = []
        seen: set[str] = set()
        for item in self.reviewer_profile_ids:
            pid = _require_non_empty_str(item, "reviewer_profile_ids[]", max_length=128)
            if pid in seen:
                raise CrossReviewError(f"duplicate reviewer profile id: {pid!r}")
            seen.add(pid)
            reviewers.append(pid)
        if not (MIN_PRESET_REVIEWERS <= len(reviewers) <= MAX_PRESET_REVIEWERS):
            raise CrossReviewError(
                f"reviewer_profile_ids must contain {MIN_PRESET_REVIEWERS} to "
                f"{MAX_PRESET_REVIEWERS} distinct configured profiles"
            )
        arbiter: str | None = None
        if self.arbiter_profile_id is not None:
            if not isinstance(self.arbiter_profile_id, str):
                raise CrossReviewError("arbiter_profile_id must be a string or null")
            stripped = self.arbiter_profile_id.strip()
            arbiter = stripped or None
            if arbiter is not None and len(arbiter) > 128:
                raise CrossReviewError("arbiter_profile_id exceeds maximum length of 128")
        min_consensus = _require_positive_int(
            self.min_blocking_consensus,
            "min_blocking_consensus",
            minimum=1,
            maximum=len(reviewers),
        )
        if not isinstance(self.require_head_sha_match, bool):
            raise CrossReviewError("require_head_sha_match must be a boolean")

        object.__setattr__(self, "id", preset_id)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "reviewer_profile_ids", tuple(reviewers))
        object.__setattr__(self, "arbiter_profile_id", arbiter)
        object.__setattr__(self, "min_blocking_consensus", min_consensus)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> CrossReviewPreset:
        if not isinstance(raw, Mapping):
            raise CrossReviewError("preset must be an object")
        raw_id = raw.get("id")
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            preset_id = f"cr-{uuid.uuid4().hex[:12]}"
        else:
            preset_id = str(raw_id).strip()
        return cls(
            id=preset_id,
            name=raw.get("name", ""),
            reviewer_profile_ids=tuple(raw.get("reviewer_profile_ids") or ()),
            arbiter_profile_id=raw.get("arbiter_profile_id"),
            min_blocking_consensus=raw.get("min_blocking_consensus", 1),
            require_head_sha_match=raw.get("require_head_sha_match", True),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "reviewer_profile_ids": list(self.reviewer_profile_ids),
            "arbiter_profile_id": self.arbiter_profile_id,
            "min_blocking_consensus": self.min_blocking_consensus,
            "require_head_sha_match": self.require_head_sha_match,
        }


@dataclass(frozen=True)
class SynthesizedFinding:
    """A deduplicated finding merged across overlapping reviewer findings."""

    finding_id: str
    path: str
    line_start: int
    line_end: int
    severity: ReviewSeverity
    category: str
    summary: str
    suggestion: str
    consensus_count: int
    total_reviewers: int
    consensus_tier: ConsensusTier
    supporting_profiles: tuple[str, ...]
    supporting_summaries: tuple[str, ...]
    merged_count: int
    qualifies_blocking: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "path": self.path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "severity": self.severity.value,
            "category": self.category,
            "summary": self.summary,
            "suggestion": self.suggestion,
            "consensus_count": self.consensus_count,
            "total_reviewers": self.total_reviewers,
            "consensus_tier": self.consensus_tier.value,
            "supporting_profiles": list(self.supporting_profiles),
            "supporting_summaries": list(self.supporting_summaries),
            "merged_count": self.merged_count,
            "qualifies_blocking": self.qualifies_blocking,
        }


@dataclass(frozen=True)
class CrossReviewSynthesis:
    """Complete deterministic cross-review synthesis bound to a ``head_sha``."""

    verdict: ReviewVerdict
    head_sha: str
    fingerprint: str
    reviewer_profile_ids: tuple[str, ...]
    arbiter_profile_id: str | None
    min_blocking_consensus: int
    findings: tuple[SynthesizedFinding, ...]
    blocking_count: int
    qualifying_blocking_count: int
    disputed_blocking_count: int
    advisory_count: int
    nit_count: int
    needs_arbiter: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "head_sha": self.head_sha,
            "fingerprint": self.fingerprint,
            "reviewer_profile_ids": list(self.reviewer_profile_ids),
            "arbiter_profile_id": self.arbiter_profile_id,
            "min_blocking_consensus": self.min_blocking_consensus,
            "findings": [item.to_dict() for item in self.findings],
            "blocking_count": self.blocking_count,
            "qualifying_blocking_count": self.qualifying_blocking_count,
            "disputed_blocking_count": self.disputed_blocking_count,
            "advisory_count": self.advisory_count,
            "nit_count": self.nit_count,
            "needs_arbiter": self.needs_arbiter,
            "reason": self.reason,
        }


def _consensus_tier(consensus_count: int, total_reviewers: int) -> ConsensusTier:
    if consensus_count <= 1:
        return ConsensusTier.SINGLE
    if total_reviewers >= 2 and consensus_count >= total_reviewers:
        return ConsensusTier.UNANIMOUS
    return ConsensusTier.MAJORITY


def _validate_reviewer_list(reviewer_profile_ids: Sequence[str]) -> tuple[str, ...]:
    if isinstance(reviewer_profile_ids, (str, bytes)) or not isinstance(
        reviewer_profile_ids, Sequence
    ):
        raise CrossReviewError("reviewer_profile_ids must be a list of profile IDs")
    reviewers: list[str] = []
    seen: set[str] = set()
    for item in reviewer_profile_ids:
        pid = _require_non_empty_str(item, "reviewer_profile_ids[]", max_length=128)
        if pid in seen:
            raise CrossReviewError(f"duplicate reviewer profile id: {pid!r}")
        seen.add(pid)
        reviewers.append(pid)
    if not reviewers:
        raise CrossReviewError("reviewer_profile_ids must contain at least one profile ID")
    return tuple(reviewers)


def _compute_fingerprint(
    head_sha: str,
    reviewer_profile_ids: tuple[str, ...],
    min_blocking_consensus: int,
    findings: Sequence[SynthesizedFinding],
) -> str:
    payload = {
        "head_sha": head_sha,
        "reviewer_profile_ids": list(reviewer_profile_ids),
        "min_blocking_consensus": min_blocking_consensus,
        "findings": [
            {
                "id": item.finding_id,
                "path": item.path,
                "line_start": item.line_start,
                "line_end": item.line_end,
                "severity": item.severity.value,
                "category": item.category,
                "consensus_count": item.consensus_count,
                "supporting_profiles": list(item.supporting_profiles),
            }
            for item in findings
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return f"cr-{hashlib.sha256(encoded).hexdigest()[:16]}"


def deduplicate_and_synthesize(
    findings: Sequence[ReviewFinding | Mapping[str, Any]],
    *,
    head_sha: str,
    reviewer_profile_ids: Sequence[str],
    min_blocking_consensus: int = 1,
    expected_head_sha: str | None = None,
    require_head_sha_match: bool = True,
    line_tolerance: int = DEFAULT_LINE_TOLERANCE,
    arbiter_profile_id: str | None = None,
) -> CrossReviewSynthesis:
    """Deterministically deduplicate findings across reviewers and synthesize a verdict.

    Findings sharing the same normalized ``path``, normalized ``category``, and
    overlapping line ranges within ``±line_tolerance`` (default ``±3``) are merged
    into a single cluster. Consensus is counted strictly over distinct
    ``reviewer_profile_id`` values so repeated findings from the same reviewer
    never inflate consensus.

    Verdict policy:
    - ``changes_requested`` when >= 1 blocking finding has
      ``consensus_count >= min_blocking_consensus``.
    - ``needs_human`` when 0 blocking findings meet consensus, yet >= 1 blocking
      finding exists (e.g., single-reviewer / disputed blocking findings when
      ``min_blocking_consensus >= 2``).
    - ``approved`` when 0 blocking findings exist (advisory and nit findings do
      not block approval).
    """
    normalized_sha = normalize_head_sha(head_sha, field="head_sha")
    if expected_head_sha is not None and str(expected_head_sha).strip():
        normalized_expected = normalize_head_sha(expected_head_sha, field="expected_head_sha")
        if require_head_sha_match and normalized_expected != normalized_sha:
            raise HeadShaDriftError(normalized_expected, normalized_sha)

    reviewers = _validate_reviewer_list(reviewer_profile_ids)
    total_reviewers = len(reviewers)
    reviewer_rank = {pid: idx for idx, pid in enumerate(reviewers)}
    consensus_threshold = _require_positive_int(
        min_blocking_consensus,
        "min_blocking_consensus",
        minimum=1,
        maximum=total_reviewers,
    )
    tolerance = _require_positive_int(
        line_tolerance,
        "line_tolerance",
        minimum=0,
        maximum=MAX_LINE_TOLERANCE,
    )
    normalized_arbiter: str | None = None
    if arbiter_profile_id is not None:
        stripped = arbiter_profile_id.strip() if isinstance(arbiter_profile_id, str) else ""
        if arbiter_profile_id and not isinstance(arbiter_profile_id, str):
            raise CrossReviewError("arbiter_profile_id must be a string or null")
        normalized_arbiter = stripped or None

    parsed: list[ReviewFinding] = []
    for raw in findings:
        item = raw if isinstance(raw, ReviewFinding) else ReviewFinding.from_mapping(raw)
        if item.reviewer_profile_id not in reviewer_rank:
            raise CrossReviewError(
                f"finding reviewer_profile_id {item.reviewer_profile_id!r} is not in reviewer_profile_ids"
            )
        parsed.append(item)

    # Sort deterministically so clustering is invariant to input ordering.
    parsed.sort(
        key=lambda f: (
            f.path,
            f.category,
            f.line_start,
            f.line_end,
            _SEVERITY_RANK[f.severity],
            reviewer_rank[f.reviewer_profile_id],
            f.summary,
            f.suggestion,
        )
    )

    clusters: list[list[ReviewFinding]] = []
    cluster_bounds: list[tuple[str, str, int, int]] = []
    for finding in parsed:
        if clusters:
            c_path, c_category, c_start, c_end = cluster_bounds[-1]
            if (
                finding.path == c_path
                and finding.category == c_category
                and finding.line_start <= c_end + tolerance
            ):
                clusters[-1].append(finding)
                cluster_bounds[-1] = (
                    c_path,
                    c_category,
                    min(c_start, finding.line_start),
                    max(c_end, finding.line_end),
                )
                continue
        clusters.append([finding])
        cluster_bounds.append((finding.path, finding.category, finding.line_start, finding.line_end))

    synthesized: list[SynthesizedFinding] = []
    for group, (c_path, c_category, c_start, c_end) in zip(clusters, cluster_bounds):
        prioritized = sorted(
            group,
            key=lambda f: (
                _SEVERITY_RANK[f.severity],
                reviewer_rank[f.reviewer_profile_id],
                f.line_start,
                f.line_end,
                f.summary,
            ),
        )
        highest_severity = prioritized[0].severity
        distinct_profiles = tuple(
            sorted(
                {f.reviewer_profile_id for f in prioritized},
                key=lambda pid: reviewer_rank[pid],
            )
        )
        consensus_count = len(distinct_profiles)
        tier = _consensus_tier(consensus_count, total_reviewers)

        distinct_summaries: list[str] = []
        for item in prioritized:
            if item.summary not in distinct_summaries:
                distinct_summaries.append(item.summary)

        distinct_suggestions: list[str] = []
        for item in prioritized:
            if item.suggestion and item.suggestion not in distinct_suggestions:
                distinct_suggestions.append(item.suggestion)

        qualifies_blocking = (
            highest_severity is ReviewSeverity.BLOCKING
            and consensus_count >= consensus_threshold
        )

        id_seed = json.dumps(
            {
                "head_sha": normalized_sha,
                "path": c_path,
                "line_start": c_start,
                "line_end": c_end,
                "category": c_category,
                "supporting_profiles": list(distinct_profiles),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        finding_id = f"crf-{hashlib.sha256(id_seed).hexdigest()[:12]}"

        synthesized.append(
            SynthesizedFinding(
                finding_id=finding_id,
                path=c_path,
                line_start=c_start,
                line_end=c_end,
                severity=highest_severity,
                category=c_category,
                summary=distinct_summaries[0],
                suggestion="\n".join(distinct_suggestions),
                consensus_count=consensus_count,
                total_reviewers=total_reviewers,
                consensus_tier=tier,
                supporting_profiles=distinct_profiles,
                supporting_summaries=tuple(distinct_summaries),
                merged_count=len(group),
                qualifies_blocking=qualifies_blocking,
            )
        )

    synthesized.sort(
        key=lambda item: (
            _SEVERITY_RANK[item.severity],
            -item.consensus_count,
            item.path,
            item.line_start,
            item.line_end,
            item.category,
            item.finding_id,
        )
    )

    blocking_items = [item for item in synthesized if item.severity is ReviewSeverity.BLOCKING]
    qualifying_blocking = [item for item in blocking_items if item.qualifies_blocking]
    disputed_blocking = [item for item in blocking_items if not item.qualifies_blocking]
    advisory_count = sum(1 for item in synthesized if item.severity is ReviewSeverity.ADVISORY)
    nit_count = sum(1 for item in synthesized if item.severity is ReviewSeverity.NIT)

    if qualifying_blocking:
        verdict = ReviewVerdict.CHANGES_REQUESTED
        reason = (
            f"{len(qualifying_blocking)} blocking finding(s) reached consensus "
            f"(>= {consensus_threshold}/{total_reviewers})"
        )
    elif disputed_blocking:
        verdict = ReviewVerdict.NEEDS_HUMAN
        reason = (
            f"{len(disputed_blocking)} blocking finding(s) lacked consensus "
            f"(< {consensus_threshold}/{total_reviewers}); human or arbiter review required"
        )
    else:
        verdict = ReviewVerdict.APPROVED
        reason = "no blocking findings across reviewers"

    findings_tuple = tuple(synthesized)
    fingerprint = _compute_fingerprint(
        normalized_sha,
        reviewers,
        consensus_threshold,
        findings_tuple,
    )

    return CrossReviewSynthesis(
        verdict=verdict,
        head_sha=normalized_sha,
        fingerprint=fingerprint,
        reviewer_profile_ids=reviewers,
        arbiter_profile_id=normalized_arbiter,
        min_blocking_consensus=consensus_threshold,
        findings=findings_tuple,
        blocking_count=len(blocking_items),
        qualifying_blocking_count=len(qualifying_blocking),
        disputed_blocking_count=len(disputed_blocking),
        advisory_count=advisory_count,
        nit_count=nit_count,
        needs_arbiter=(verdict is ReviewVerdict.NEEDS_HUMAN and normalized_arbiter is not None),
        reason=reason,
    )


# --- Settings-backed preset CRUD ---


def _decode_presets(raw: str | None) -> list[CrossReviewPreset]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, list):
        return []
    presets: list[CrossReviewPreset] = []
    for entry in parsed:
        if not isinstance(entry, Mapping):
            continue
        try:
            presets.append(CrossReviewPreset.from_mapping(entry))
        except CrossReviewError:
            continue
    return presets


def _encode_presets(presets: Sequence[CrossReviewPreset]) -> str:
    return json.dumps([preset.to_dict() for preset in presets], ensure_ascii=False, separators=(",", ":"))


async def _configured_profile_ids(*, pool: asyncpg.Pool | None = None) -> set[str]:
    rows = await db_profiles.list_profiles(pool=pool)
    return {str(row["id"]) for row in rows if isinstance(row, Mapping) and row.get("id")}


async def list_presets(*, pool: asyncpg.Pool | None = None) -> list[CrossReviewPreset]:
    """Read all saved cross-review presets from ``system_settings``."""
    stored = await system_settings.get_settings([PRESETS_SETTING_KEY], pool=pool)
    return _decode_presets(stored.get(PRESETS_SETTING_KEY))


async def get_preset(preset_id: str, *, pool: asyncpg.Pool | None = None) -> CrossReviewPreset | None:
    """Look up a single cross-review preset by ID."""
    target = _require_non_empty_str(preset_id, "preset_id", max_length=64)
    for preset in await list_presets(pool=pool):
        if preset.id == target:
            return preset
    return None


async def save_preset(
    preset_input: CrossReviewPreset | Mapping[str, Any],
    *,
    pool: asyncpg.Pool | None = None,
) -> CrossReviewPreset:
    """Validate and upsert a cross-review preset in ``system_settings``.

    Validates every reviewer profile ID and optional arbiter profile ID against
    the configured Agent Profiles in ``agent_profiles``.
    """
    preset = (
        preset_input
        if isinstance(preset_input, CrossReviewPreset)
        else CrossReviewPreset.from_mapping(preset_input)
    )
    known_ids = await _configured_profile_ids(pool=pool)
    referenced: list[str] = list(preset.reviewer_profile_ids)
    if preset.arbiter_profile_id is not None and preset.arbiter_profile_id not in referenced:
        referenced.append(preset.arbiter_profile_id)
    missing = [pid for pid in referenced if pid not in known_ids]
    if missing:
        raise UnknownProfileError(missing)

    existing = await list_presets(pool=pool)
    name_key = preset.name.casefold()
    for item in existing:
        if item.id != preset.id and item.name.casefold() == name_key:
            raise PresetConflictError(f"a cross-review preset named {preset.name!r} already exists")

    updated: list[CrossReviewPreset] = []
    replaced = False
    for item in existing:
        if item.id == preset.id:
            updated.append(preset)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        updated.append(preset)

    await system_settings.put_settings({PRESETS_SETTING_KEY: _encode_presets(updated)}, pool=pool)
    return preset


async def delete_preset(preset_id: str, *, pool: asyncpg.Pool | None = None) -> bool:
    """Delete a cross-review preset by ID. Returns True if it existed and was removed."""
    target = _require_non_empty_str(preset_id, "preset_id", max_length=64)
    existing = await list_presets(pool=pool)
    remaining = [item for item in existing if item.id != target]
    if len(remaining) == len(existing):
        return False
    encoded = _encode_presets(remaining) if remaining else None
    await system_settings.put_settings({PRESETS_SETTING_KEY: encoded}, pool=pool)
    return True
