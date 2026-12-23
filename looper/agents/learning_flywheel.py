"""Diff-Gated Self-Learning Flywheel for Digital Employees.

Turns operator corrections and review feedback into structured, auditable
``learning_proposals`` with unified diffs and ``base_sha256`` drift protection:

- Playbook proposals NEVER auto-apply. On operator approval, the gate verifies
  that ``base_sha256`` still matches the current Playbook ``sop_markdown``
  (raising ``ProposalConflictError`` / HTTP 409 ``conflict`` on drift!),
  atomically updates ``manager_playbooks`` with a version bump, and marks the
  proposal ``applied``.
- Knowledge-note proposals NEVER bypass vault / ``obs-srv`` Diff control. On
  operator approval, the gate marks them ``approved`` with
  ``ready_for_vault_apply=True`` for explicit vault application.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

import difflib
import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any

from ..db import inbound_bus_and_learning as db_inbound
from . import playbooks


class ProposalTargetKind(str, Enum):
    PLAYBOOK = "playbook"
    KNOWLEDGE_NOTE = "knowledge_note"
    ROUTING_RULE = "routing_rule"


class ProposalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"


class ProposalDecision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class LearningProposalError(ValueError):
    """Typed validation error for learning proposals."""

    code: str = "invalid"


class ProposalConflictError(LearningProposalError):
    """Raised on base_sha256 drift or non-pending state transitions (HTTP 409)."""

    code: str = "conflict"

    def __init__(
        self,
        message: str,
        *,
        expected_sha256: str | None = None,
        actual_sha256: str | None = None,
    ) -> None:
        self.expected_sha256 = expected_sha256
        self.actual_sha256 = actual_sha256
        super().__init__(message)


def sha256_text(text: str) -> str:
    """Return the lowercase hexadecimal SHA-256 digest of UTF-8 ``text``."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _split_lines_for_diff(text: str) -> list[str]:
    if not text:
        return []
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = lines[-1] + "\n"
    return lines


def generate_unified_diff(
    base_content: str,
    proposed_content: str,
    *,
    from_label: str = "before",
    to_label: str = "after",
) -> str:
    """Generate a deterministic unified diff between ``base_content`` and ``proposed_content``."""
    diff_lines = difflib.unified_diff(
        _split_lines_for_diff(base_content or ""),
        _split_lines_for_diff(proposed_content or ""),
        fromfile=from_label,
        tofile=to_label,
        n=3,
    )
    return "".join(diff_lines)


def _validate_note_path(note_path: str) -> str:
    cleaned = (note_path or "").strip().replace("\\", "/")
    if not cleaned:
        raise LearningProposalError("note_path must be a non-empty relative path")
    if cleaned.startswith("/"):
        raise LearningProposalError("note_path must be a relative vault path, not absolute")
    parts = [segment for segment in cleaned.split("/") if segment]
    if not parts or any(segment in (".", "..") for segment in parts):
        raise LearningProposalError("note_path must not contain '.' or '..' traversal segments")
    return "/".join(parts)


@dataclass(frozen=True)
class LearningProposal:
    """In-memory typed snapshot of a ``learning_proposals`` row."""

    proposal_id: str
    manager_id: str
    target_kind: ProposalTargetKind
    target_ref: str
    title: str
    rationale: str = ""
    base_sha256: str = ""
    proposed_diff: str = ""
    proposed_content: str = ""
    status: ProposalStatus = ProposalStatus.PENDING
    reviewer_note: str = ""
    created_at: str | None = None
    updated_at: str | None = None

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> LearningProposal:
        kind_raw = raw.get("target_kind", "")
        kind = kind_raw if isinstance(kind_raw, ProposalTargetKind) else ProposalTargetKind(str(kind_raw))
        status_raw = raw.get("status", ProposalStatus.PENDING.value)
        status = status_raw if isinstance(status_raw, ProposalStatus) else ProposalStatus(str(status_raw))
        return cls(
            proposal_id=str(raw.get("proposal_id") or ""),
            manager_id=str(raw.get("manager_id") or ""),
            target_kind=kind,
            target_ref=str(raw.get("target_ref") or ""),
            title=str(raw.get("title") or ""),
            rationale=str(raw.get("rationale") or ""),
            base_sha256=str(raw.get("base_sha256") or ""),
            proposed_diff=str(raw.get("proposed_diff") or ""),
            proposed_content=str(raw.get("proposed_content") or ""),
            status=status,
            reviewer_note=str(raw.get("reviewer_note") or ""),
            created_at=str(raw["created_at"]) if raw.get("created_at") is not None else None,
            updated_at=str(raw["updated_at"]) if raw.get("updated_at") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "manager_id": self.manager_id,
            "target_kind": self.target_kind.value,
            "target_ref": self.target_ref,
            "title": self.title,
            "rationale": self.rationale,
            "base_sha256": self.base_sha256,
            "proposed_diff": self.proposed_diff,
            "proposed_content": self.proposed_content,
            "status": self.status.value,
            "reviewer_note": self.reviewer_note,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class LearningDecisionResult:
    """Outcome of running the Diff-gated approval/rejection state transition."""

    proposal: LearningProposal
    decision: ProposalDecision
    applied_to_target: bool
    ready_for_vault_apply: bool
    verified_base_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal": self.proposal.to_dict(),
            "decision": self.decision.value,
            "applied_to_target": self.applied_to_target,
            "ready_for_vault_apply": self.ready_for_vault_apply,
            "verified_base_sha256": self.verified_base_sha256,
        }


def _coerce_proposal(proposal: LearningProposal | Mapping[str, Any]) -> LearningProposal:
    return proposal if isinstance(proposal, LearningProposal) else LearningProposal.from_mapping(proposal)


def create_playbook_proposal(
    *,
    manager_id: str,
    playbook_slug: str,
    title: str,
    current_sop_markdown: str,
    proposed_sop_markdown: str,
    rationale: str = "",
    proposal_id: str | None = None,
) -> LearningProposal:
    """Build a pending, Diff-gated Playbook update proposal (never auto-applied)."""
    mgr = (manager_id or "").strip()
    if not mgr:
        raise LearningProposalError("manager_id must be non-empty")
    slug = playbooks.normalize_slug(playbook_slug)
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise LearningProposalError("title must be non-empty")
    base = current_sop_markdown or ""
    proposed = proposed_sop_markdown or ""
    if base == proposed:
        raise LearningProposalError("proposed Playbook content is identical to current content")
    diff_text = generate_unified_diff(
        base,
        proposed,
        from_label=f"playbook/{slug} (current)",
        to_label=f"playbook/{slug} (proposed)",
    )
    return LearningProposal(
        proposal_id=(proposal_id or "").strip() or f"lp-{uuid.uuid4().hex[:12]}",
        manager_id=mgr,
        target_kind=ProposalTargetKind.PLAYBOOK,
        target_ref=slug,
        title=cleaned_title,
        rationale=(rationale or "").strip(),
        base_sha256=sha256_text(base),
        proposed_diff=diff_text,
        proposed_content=proposed,
        status=ProposalStatus.PENDING,
        reviewer_note="",
    )


def create_knowledge_note_proposal(
    *,
    manager_id: str,
    note_path: str,
    title: str,
    current_content: str,
    proposed_content: str,
    rationale: str = "",
    proposal_id: str | None = None,
) -> LearningProposal:
    """Build a pending, Diff-gated knowledge-note proposal for explicit vault apply."""
    mgr = (manager_id or "").strip()
    if not mgr:
        raise LearningProposalError("manager_id must be non-empty")
    clean_path = _validate_note_path(note_path)
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise LearningProposalError("title must be non-empty")
    base = current_content or ""
    proposed = proposed_content or ""
    if base == proposed:
        raise LearningProposalError("proposed knowledge note content is identical to current content")
    diff_text = generate_unified_diff(
        base,
        proposed,
        from_label=f"vault/{clean_path} (current)",
        to_label=f"vault/{clean_path} (proposed)",
    )
    return LearningProposal(
        proposal_id=(proposal_id or "").strip() or f"lp-{uuid.uuid4().hex[:12]}",
        manager_id=mgr,
        target_kind=ProposalTargetKind.KNOWLEDGE_NOTE,
        target_ref=clean_path,
        title=cleaned_title,
        rationale=(rationale or "").strip(),
        base_sha256=sha256_text(base),
        proposed_diff=diff_text,
        proposed_content=proposed,
        status=ProposalStatus.PENDING,
        reviewer_note="",
    )


def create_routing_rule_proposal(
    *,
    manager_id: str,
    rule_ref: str,
    title: str,
    current_content: str,
    proposed_content: str,
    rationale: str = "",
    proposal_id: str | None = None,
) -> LearningProposal:
    """Build a pending, Diff-gated routing-rule proposal."""
    mgr = (manager_id or "").strip()
    if not mgr:
        raise LearningProposalError("manager_id must be non-empty")
    cleaned_ref = (rule_ref or "").strip()
    if not cleaned_ref:
        raise LearningProposalError("rule_ref must be non-empty")
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        raise LearningProposalError("title must be non-empty")
    base = current_content or ""
    proposed = proposed_content or ""
    if base == proposed:
        raise LearningProposalError("proposed routing rule content is identical to current content")
    diff_text = generate_unified_diff(
        base,
        proposed,
        from_label=f"routing_rule/{cleaned_ref} (current)",
        to_label=f"routing_rule/{cleaned_ref} (proposed)",
    )
    return LearningProposal(
        proposal_id=(proposal_id or "").strip() or f"lp-{uuid.uuid4().hex[:12]}",
        manager_id=mgr,
        target_kind=ProposalTargetKind.ROUTING_RULE,
        target_ref=cleaned_ref,
        title=cleaned_title,
        rationale=(rationale or "").strip(),
        base_sha256=sha256_text(base),
        proposed_diff=diff_text,
        proposed_content=proposed,
        status=ProposalStatus.PENDING,
        reviewer_note="",
    )


def decide_learning_proposal(
    proposal: LearningProposal | Mapping[str, Any],
    *,
    decision: ProposalDecision | str,
    reviewer_note: str = "",
    current_content: str | None = None,
) -> LearningDecisionResult:
    """Evaluate an operator approve/reject decision under the strict Diff approval gate.

    - Only ``pending`` proposals may be decided; otherwise raises ``ProposalConflictError``.
    - On ``reject``: marks ``rejected`` without modifying any target.
    - On ``approve`` for ``playbook``: requires ``current_content`` and verifies
      ``sha256_text(current_content) == proposal.base_sha256`` (raising
      ``ProposalConflictError`` on drift), returning ``status="applied"``.
    - On ``approve`` for ``knowledge_note``: verifies ``base_sha256`` if
      ``current_content`` is provided and marks ``approved`` with
      ``ready_for_vault_apply=True`` (never bypassing vault Diff control).
    """
    current = _coerce_proposal(proposal)
    try:
        parsed_decision = (
            decision
            if isinstance(decision, ProposalDecision)
            else ProposalDecision(str(decision).strip().lower())
        )
    except ValueError:
        raise LearningProposalError(
            f"unsupported decision {decision!r}; expected 'approve' or 'reject'"
        ) from None

    if current.status is not ProposalStatus.PENDING:
        raise ProposalConflictError(
            f"proposal {current.proposal_id!r} is already {current.status.value!r}"
        )

    note = (reviewer_note or "").strip()

    if parsed_decision is ProposalDecision.REJECT:
        updated = replace(current, status=ProposalStatus.REJECTED, reviewer_note=note)
        return LearningDecisionResult(
            proposal=updated,
            decision=parsed_decision,
            applied_to_target=False,
            ready_for_vault_apply=False,
        )

    # Approve path
    if current.target_kind is ProposalTargetKind.PLAYBOOK:
        if current_content is None:
            raise LearningProposalError(
                "current_content is required to verify base_sha256 before approving a playbook proposal"
            )
        actual_sha = sha256_text(current_content)
        if not current.base_sha256 or actual_sha != current.base_sha256:
            raise ProposalConflictError(
                f"playbook {current.target_ref!r} drifted since proposal {current.proposal_id!r} was created",
                expected_sha256=current.base_sha256,
                actual_sha256=actual_sha,
            )
        updated = replace(current, status=ProposalStatus.APPLIED, reviewer_note=note)
        return LearningDecisionResult(
            proposal=updated,
            decision=parsed_decision,
            applied_to_target=True,
            ready_for_vault_apply=False,
            verified_base_sha256=actual_sha,
        )

    verified_sha = ""
    if current_content is not None and current.base_sha256:
        actual_sha = sha256_text(current_content)
        if actual_sha != current.base_sha256:
            raise ProposalConflictError(
                f"{current.target_kind.value} {current.target_ref!r} drifted since proposal "
                f"{current.proposal_id!r} was created",
                expected_sha256=current.base_sha256,
                actual_sha256=actual_sha,
            )
        verified_sha = actual_sha

    updated = replace(current, status=ProposalStatus.APPROVED, reviewer_note=note)
    return LearningDecisionResult(
        proposal=updated,
        decision=parsed_decision,
        applied_to_target=False,
        ready_for_vault_apply=(current.target_kind is ProposalTargetKind.KNOWLEDGE_NOTE),
        verified_base_sha256=verified_sha,
    )


async def read_vault_note_for_proposal(note_path: str) -> tuple[str, str | None, bool]:
    """Read current note text & sha256 from the active knowledge vault (files or obs-srv).

    Returns ``(content_text, sha256_or_none, exists)``. When the note does not exist yet,
    returns ``("", None, False)``. Raises ``LearningProposalError`` if no vault holds or read fails.
    """
    from . import vault, vault_obs_srv
    from .ops import ErrorCode, OpError

    clean_path = _validate_note_path(note_path)
    config, problem = await vault.load_any()
    if config is None:
        raise LearningProposalError(f"knowledge vault is not available: {problem or 'not configured'}")
    try:
        if config.backend == vault.OBS_SRV:
            note = await vault_obs_srv.read_note(config, clean_path)
            if note.data is None:
                return "", None, False
            return note.data.decode("utf-8"), note.sha256, True
        found = await vault.read(config, clean_path)
        return str(found.get("content") or ""), str(found.get("sha256") or "") or None, True
    except OpError as exc:
        if exc.code is ErrorCode.NOT_FOUND:
            return "", None, False
        raise LearningProposalError(f"failed to read vault note {clean_path!r}: {exc}") from None


async def apply_learning_proposal_decision(
    proposal_id: str,
    *,
    decision: ProposalDecision | str,
    reviewer_note: str = "",
    current_content: str | None = None,
    apply_to_vault: bool = False,
    pool=None,
) -> dict[str, Any]:
    """Load, verify, and persist an operator decision for ``proposal_id``."""
    row = await db_inbound.get_learning_proposal(proposal_id, pool=pool)
    if row is None:
        raise LookupError(f"learning proposal {proposal_id!r} not found")

    proposal = LearningProposal.from_mapping(row)
    existing_playbook: dict[str, Any] | None = None
    effective_current_content = current_content
    live_vault_sha256: str | None = None

    if proposal.target_kind is ProposalTargetKind.PLAYBOOK and str(decision).strip().lower() == "approve":
        existing_playbook = await db_inbound.find_playbook_for_proposal(
            proposal.manager_id,
            proposal.target_ref,
            pool=pool,
        )
        if effective_current_content is None:
            effective_current_content = (
                str(existing_playbook["sop_markdown"]) if existing_playbook is not None else ""
            )

    if (
        proposal.target_kind is ProposalTargetKind.KNOWLEDGE_NOTE
        and str(decision).strip().lower() == "approve"
        and apply_to_vault
    ):
        live_text, live_sha, _exists = await read_vault_note_for_proposal(proposal.target_ref)
        live_vault_sha256 = live_sha
        if effective_current_content is None:
            effective_current_content = live_text

    result = decide_learning_proposal(
        proposal,
        decision=decision,
        reviewer_note=reviewer_note,
        current_content=effective_current_content,
    )

    if (
        apply_to_vault
        and result.ready_for_vault_apply
        and proposal.target_kind is ProposalTargetKind.KNOWLEDGE_NOTE
    ):
        from . import vault
        from .ops import ErrorCode, OpError

        config, problem = await vault.load_any()
        if config is None:
            raise LearningProposalError(f"knowledge vault is not available: {problem or 'not configured'}")
        reason = f"learning proposal {proposal.proposal_id}: {proposal.title}".replace("\n", " ").strip()[:180]
        try:
            vault_res = await vault.write(
                config,
                proposal.target_ref,
                proposal.proposed_content,
                live_vault_sha256,
                reason,
                task_id=proposal.proposal_id,
                who=proposal.manager_id,
                attended=True,
            )
        except OpError as exc:
            if exc.code is ErrorCode.CONFLICT:
                raise ProposalConflictError(
                    f"knowledge note {proposal.target_ref!r} changed concurrently in vault: {exc}",
                    expected_sha256=proposal.base_sha256,
                ) from None
            raise LearningProposalError(f"vault write failed for {proposal.target_ref!r}: {exc}") from None
        persisted_proposal = await db_inbound.update_learning_proposal_status(
            proposal.proposal_id,
            status=ProposalStatus.APPLIED.value,
            reviewer_note=result.proposal.reviewer_note,
            pool=pool,
        )
        if persisted_proposal is None:
            raise LookupError(f"learning proposal {proposal_id!r} not found")
        return {
            "proposal": persisted_proposal,
            "applied_playbook": None,
            "ready_for_vault_apply": False,
            "verified_base_sha256": result.verified_base_sha256,
            "vault_write": {
                "path": str(vault_res.get("path") or proposal.target_ref),
                "sha256": str(vault_res.get("sha256") or ""),
                "commit": vault_res.get("commit"),
                "backend": config.backend,
            },
        }

    if result.applied_to_target and proposal.target_kind is ProposalTargetKind.PLAYBOOK:
        slug = (
            str(existing_playbook["slug"])
            if existing_playbook is not None
            else playbooks.normalize_slug(proposal.target_ref)
        )
        persisted_proposal, persisted_playbook = await db_inbound.apply_playbook_proposal_atomically(
            proposal.proposal_id,
            manager_id=proposal.manager_id,
            slug=slug,
            title=str(existing_playbook["title"]) if existing_playbook is not None else proposal.title,
            sop_markdown=proposal.proposed_content,
            trigger_keywords=(
                existing_playbook["trigger_keywords"] if existing_playbook is not None else ()
            ),
            required_tools=(
                existing_playbook["required_tools"] if existing_playbook is not None else ()
            ),
            stakes_level=(
                str(existing_playbook["stakes_level"]) if existing_playbook is not None else "medium"
            ),
            enabled=bool(existing_playbook["enabled"]) if existing_playbook is not None else True,
            reviewer_note=result.proposal.reviewer_note,
            playbook_id=str(existing_playbook["playbook_id"]) if existing_playbook is not None else None,
            pool=pool,
        )
        return {
            "proposal": persisted_proposal,
            "applied_playbook": persisted_playbook,
            "ready_for_vault_apply": False,
            "verified_base_sha256": result.verified_base_sha256,
        }

    persisted_proposal = await db_inbound.update_learning_proposal_status(
        proposal.proposal_id,
        status=result.proposal.status.value,
        reviewer_note=result.proposal.reviewer_note,
        pool=pool,
    )
    if persisted_proposal is None:
        raise LookupError(f"learning proposal {proposal_id!r} not found")
    return {
        "proposal": persisted_proposal,
        "applied_playbook": None,
        "ready_for_vault_apply": result.ready_for_vault_apply,
        "verified_base_sha256": result.verified_base_sha256,
    }
