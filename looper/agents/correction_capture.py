"""Deterministic Human Correction Auto-Capture (Wave 9-D).

Captures operator corrections into diff-gated, ``PENDING`` learning proposals
without invoking any model and without ever auto-approving or mutating durable
Playbooks or knowledge notes:

- Deterministically strips volatile ephemeral task tokens (PR/MR/issue refs,
  git commit SHAs, ISO-8601 timestamps, absolute local paths) and redacts
  credential-like strings (``sanitize_correction_lesson``);
- Filters out empty or trivial acknowledgements (``is_actionable_correction``);
- Attaches mandatory provenance ``[source:<source_id>; date:<YYYY-MM-DD>]``;
- Persists a ``PENDING`` ``LearningProposal`` via ``learning_flywheel`` and
  ``looper.db.inbound_bus_and_learning``;
- Runs ``rule_of_three.detect_rule_of_three`` over recent proposals for the
  manager so recurring corrections (``>= 3``) are surfaced for promotion to
  deterministic rules.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from ..db import inbound_bus_and_learning as db_inbound
from . import learning_flywheel, rule_of_three

MIN_ACTIONABLE_NON_WHITESPACE_CHARS = 12

_TRIVIAL_ACKNOWLEDGEMENTS: frozenset[str] = frozenset({
    "ok",
    "okay",
    "lgtm",
    "retry",
    "ack",
    "yes",
    "no",
    "go",
    "done",
    "continue",
    "thanks",
    "thank you",
    "thx",
    "继续",
    "重试",
    "好的",
    "收到",
    "行",
    "可以",
    "没问题",
    "谢谢",
})

# Credential redaction runs first so secret tokens are never partially rewritten
# by commit-SHA or path patterns.
_BEARER_CREDENTIAL_RE = re.compile(r"(?i)\bBearer\s+[^\s,;)\]\}>\"']+")
_GITHUB_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")

# Volatile ephemeral task tokens.
_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_LOCAL_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Users|home|tmp|var/folders)/[^\s'\"`)\]\}>，。；：]+"
)
_ISSUE_PR_MR_REF_RE = re.compile(r"(?:#\d+|(?<![A-Za-z0-9_])!\d+)\b")
_EXPLICIT_COMMIT_SHA_RE = re.compile(r"(?i)\b(commit\s+)[0-9a-f]{7,40}\b")
_STANDALONE_COMMIT_SHA_RE = re.compile(
    r"\b(?=[0-9a-fA-F]*[0-9])(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b"
)
_WHITESPACE_RE = re.compile(r"\s+")
_TRAILING_PUNCT_RE = re.compile(r"[\s.,!?;:。！？；：]+$")


def sanitize_correction_lesson(raw_text: str) -> str:
    """Deterministically strip volatile tokens and redact credentials from feedback."""
    if not isinstance(raw_text, str):
        return ""
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n")

    # 1. Credential redaction.
    text = _BEARER_CREDENTIAL_RE.sub("[REDACTED]", text)
    text = _GITHUB_TOKEN_RE.sub("[REDACTED]", text)
    text = _API_KEY_RE.sub("[REDACTED]", text)

    # 2. ISO-8601 timestamps.
    text = _ISO_TIMESTAMP_RE.sub("<timestamp>", text)

    # 3. Absolute local filesystem paths.
    text = _LOCAL_ABS_PATH_RE.sub("<path>", text)

    # 4. PR / MR / issue references (#123, !456).
    text = _ISSUE_PR_MR_REF_RE.sub("#<id>", text)

    # 5. Git commit hex SHAs (explicit `commit <hex>` and 7-40 char mixed hex).
    text = _EXPLICIT_COMMIT_SHA_RE.sub(r"\1<sha>", text)
    text = _STANDALONE_COMMIT_SHA_RE.sub("<sha>", text)

    # 6. Collapse excessive whitespace.
    return _WHITESPACE_RE.sub(" ", text).strip()


def is_actionable_correction(sanitized: str) -> bool:
    """Return False for empty, trivial acknowledgement, or overly short feedback."""
    if not isinstance(sanitized, str):
        return False
    cleaned = sanitized.strip()
    if not cleaned:
        return False
    normalized_ack = _TRAILING_PUNCT_RE.sub("", cleaned).strip().lower()
    if normalized_ack in _TRIVIAL_ACKNOWLEDGEMENTS:
        return False
    compact_len = len(_WHITESPACE_RE.sub("", cleaned))
    return compact_len >= MIN_ACTIONABLE_NON_WHITESPACE_CHARS


def _format_provenance(source_id: str, now: datetime | None) -> str:
    clean_source = _WHITESPACE_RE.sub(" ", (source_id or "").strip())
    if not clean_source:
        raise ValueError("source_id must be a non-empty string")
    clean_source = clean_source.replace(";", "_").replace("]", ")")
    ts = now if now is not None else datetime.now(UTC)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    else:
        ts = ts.astimezone(UTC)
    date_str = ts.strftime("%Y-%m-%d")
    return f"[source:{clean_source}; date:{date_str}]"


def _build_pending_proposal(
    *,
    manager_id: str,
    target_kind: learning_flywheel.ProposalTargetKind,
    target_ref: str,
    title: str,
    current_content: str,
    proposed_content: str,
    rationale: str,
) -> learning_flywheel.LearningProposal:
    if target_kind is learning_flywheel.ProposalTargetKind.PLAYBOOK:
        return learning_flywheel.create_playbook_proposal(
            manager_id=manager_id,
            playbook_slug=target_ref,
            title=title,
            current_sop_markdown=current_content,
            proposed_sop_markdown=proposed_content,
            rationale=rationale,
        )
    if target_kind is learning_flywheel.ProposalTargetKind.KNOWLEDGE_NOTE:
        return learning_flywheel.create_knowledge_note_proposal(
            manager_id=manager_id,
            note_path=target_ref,
            title=title,
            current_content=current_content,
            proposed_content=proposed_content,
            rationale=rationale,
        )
    return learning_flywheel.create_routing_rule_proposal(
        manager_id=manager_id,
        rule_ref=target_ref,
        title=title,
        current_content=current_content,
        proposed_content=proposed_content,
        rationale=rationale,
    )


async def capture_human_correction(
    *,
    manager_id: str = "manager",
    source_id: str,
    raw_feedback: str,
    target_kind: str = "playbook",
    target_ref: str = "general",
    now: datetime | None = None,
    title: str | None = None,
    current_content: str = "",
    rule_of_three_threshold: int = rule_of_three.DEFAULT_RULE_OF_THREE_THRESHOLD,
    pool=None,
) -> dict[str, Any]:
    """Sanitize human feedback, draft a ``PENDING`` proposal, and run Rule-of-Three detection.

    Never auto-approves proposals and never directly mutates Playbooks or memory.
    """
    clean_manager_id = (manager_id or "").strip()
    if not clean_manager_id:
        raise ValueError("manager_id must be a non-empty string")
    provenance = _format_provenance(source_id, now)

    try:
        parsed_kind = (
            target_kind
            if isinstance(target_kind, learning_flywheel.ProposalTargetKind)
            else learning_flywheel.ProposalTargetKind(str(target_kind).strip().lower())
        )
    except ValueError:
        allowed = ", ".join(k.value for k in learning_flywheel.ProposalTargetKind)
        raise ValueError(f"unsupported target_kind {target_kind!r}; expected one of: {allowed}") from None

    sanitized = sanitize_correction_lesson(raw_feedback)
    if not is_actionable_correction(sanitized):
        return {
            "captured": False,
            "reason": "non_actionable",
            "sanitized_lesson": sanitized,
        }

    lesson_line = f"- {sanitized} {provenance}"
    base = current_content or ""
    if base.strip():
        proposed_content = f"{base.rstrip()}\n{lesson_line}\n"
    else:
        proposed_content = f"## Captured Corrections\n\n{lesson_line}\n"

    cleaned_title = (title or "").strip() or f"Correction: {sanitized[:80]}"
    rationale = f"Deterministic human correction capture {provenance}"

    draft = _build_pending_proposal(
        manager_id=clean_manager_id,
        target_kind=parsed_kind,
        target_ref=target_ref,
        title=cleaned_title,
        current_content=base,
        proposed_content=proposed_content,
        rationale=rationale,
    )

    persisted = await db_inbound.create_learning_proposal(
        proposal_id=draft.proposal_id,
        manager_id=draft.manager_id,
        target_kind=draft.target_kind.value,
        target_ref=draft.target_ref,
        title=draft.title,
        rationale=draft.rationale,
        base_sha256=draft.base_sha256,
        proposed_diff=draft.proposed_diff,
        proposed_content=draft.proposed_content,
        status=learning_flywheel.ProposalStatus.PENDING.value,
        reviewer_note="",
        pool=pool,
    )

    recent = await db_inbound.list_learning_proposals(
        clean_manager_id,
        limit=200,
        pool=pool,
    )
    proposals_for_analysis = list(recent)
    persisted_id = str(persisted.get("proposal_id") or "")
    if persisted_id and not any(str(row.get("proposal_id") or "") == persisted_id for row in proposals_for_analysis):
        proposals_for_analysis.insert(0, persisted)

    candidates = rule_of_three.detect_rule_of_three(
        proposals_for_analysis,
        threshold=rule_of_three_threshold,
    )

    return {
        "captured": True,
        "proposal": persisted,
        "sanitized_lesson": sanitized,
        "provenance": provenance,
        "rule_of_three": [candidate.to_dict() for candidate in candidates],
    }
