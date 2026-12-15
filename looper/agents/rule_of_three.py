"""Cursor "Rule of Three" Repeat-Correction Detector for Digital Employees (DE-4).

Groups pending, approved, applied, and rejected learning proposals and operator
corrections by normalized ``(manager_id, target_kind, normalized_tag)``. When a
correction pattern recurs ``threshold`` or more times (default ``3``), it emits
a deterministic promotion candidate flagged
``recommendation="promote_to_deterministic_rule"``.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_RULE_OF_THREE_THRESHOLD = 3
RECOMMENDATION_PROMOTE = "promote_to_deterministic_rule"

_TAG_SPLIT_RE = re.compile(r"[^a-z0-9]+")


def _as_mapping(item: Any) -> Mapping[str, Any]:
    if isinstance(item, Mapping):
        return item
    if hasattr(item, "to_dict") and callable(item.to_dict):
        result = item.to_dict()
        if isinstance(result, Mapping):
            return result
    raise TypeError(f"expected mapping or object with to_dict(), got {type(item).__name__}")


def normalize_tag_text(raw: str) -> str:
    """Normalize a tag, target_ref, or title into a canonical kebab-case key."""
    cleaned = _TAG_SPLIT_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return cleaned


def extract_normalized_tag(proposal: Mapping[str, Any]) -> str:
    """Derive a stable normalized grouping tag from a learning proposal or correction."""
    for key in ("normalized_tag", "tag", "correction_tag", "category", "target_ref", "title"):
        value = proposal.get(key)
        if isinstance(value, str) and value.strip():
            normalized = normalize_tag_text(value)
            if normalized:
                return normalized
    return ""


@dataclass(frozen=True)
class RuleOfThreeCandidate:
    """Repeat-correction group ready to be promoted into a deterministic rule."""

    manager_id: str
    target_kind: str
    normalized_tag: str
    count: int
    threshold: int
    recommendation: str
    status_breakdown: Mapping[str, int]
    proposal_ids: tuple[str, ...]
    sample_titles: tuple[str, ...]
    latest_updated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "manager_id": self.manager_id,
            "target_kind": self.target_kind,
            "normalized_tag": self.normalized_tag,
            "count": self.count,
            "threshold": self.threshold,
            "recommendation": self.recommendation,
            "status_breakdown": dict(self.status_breakdown),
            "proposal_ids": list(self.proposal_ids),
            "sample_titles": list(self.sample_titles),
            "latest_updated_at": self.latest_updated_at,
        }


def detect_rule_of_three(
    proposals: Iterable[Any],
    *,
    threshold: int = DEFAULT_RULE_OF_THREE_THRESHOLD,
) -> list[RuleOfThreeCandidate]:
    """Pure analyzer returning repeat-correction groups with ``count >= threshold``.

    Groups pending, approved, applied, and rejected learning proposals &
    corrections by normalized ``(manager_id, target_kind, normalized_tag)`` and
    flags every qualifying group with
    ``recommendation="promote_to_deterministic_rule"``.
    """
    if type(threshold) is not int or threshold < 1:
        raise ValueError("threshold must be a positive integer")

    buckets: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for item in proposals:
        row = _as_mapping(item)
        manager_id = str(row.get("manager_id") or "").strip()
        target_kind = str(row.get("target_kind") or "").strip().lower()
        normalized_tag = extract_normalized_tag(row)
        if not manager_id or not target_kind or not normalized_tag:
            continue
        key = (manager_id, target_kind, normalized_tag)
        buckets.setdefault(key, []).append(row)

    candidates: list[RuleOfThreeCandidate] = []
    for (manager_id, target_kind, normalized_tag), items in buckets.items():
        if len(items) < threshold:
            continue

        status_counts: dict[str, int] = {}
        proposal_ids: list[str] = []
        sample_titles: list[str] = []
        seen_titles: set[str] = set()
        latest_ts: str | None = None

        for entry in items:
            status = str(entry.get("status") or "pending").strip().lower() or "pending"
            status_counts[status] = status_counts.get(status, 0) + 1

            pid = str(entry.get("proposal_id") or entry.get("id") or "").strip()
            if pid:
                proposal_ids.append(pid)

            title = str(entry.get("title") or "").strip()
            if title and title not in seen_titles and len(sample_titles) < 5:
                seen_titles.add(title)
                sample_titles.append(title)

            ts = entry.get("updated_at") or entry.get("created_at")
            if isinstance(ts, str) and ts.strip():
                ts_str = ts.strip()
                if latest_ts is None or ts_str > latest_ts:
                    latest_ts = ts_str

        candidates.append(
            RuleOfThreeCandidate(
                manager_id=manager_id,
                target_kind=target_kind,
                normalized_tag=normalized_tag,
                count=len(items),
                threshold=threshold,
                recommendation=RECOMMENDATION_PROMOTE,
                status_breakdown=dict(sorted(status_counts.items())),
                proposal_ids=tuple(proposal_ids),
                sample_titles=tuple(sample_titles),
                latest_updated_at=latest_ts,
            )
        )

    candidates.sort(
        key=lambda c: (-c.count, c.manager_id, c.target_kind, c.normalized_tag)
    )
    return candidates
