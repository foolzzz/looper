"""Typed Inter-Employee Collaboration Protocol for Digital Employees (DE-4).

Enforces three typed collaboration primitives with strict safety invariants:

- ``question``: cross-employee consultation with max ``hop_depth <= 2`` loop
  guard (rejects ``hop_depth > 2`` and self-questions);
- ``handoff``: formal ownership transfer — strictly refuses
  ``caller_tier == "worker"`` with ``PublicOpError(ErrorCode.FORBIDDEN)``
  (HTTP 403) so sub-workers can never re-delegate unauthorizedly;
- ``status``: one-way progress/status log recorded directly as
  ``state="logged"`` with ``wakes_target=False`` (zero ping-pong loops).

All collaboration exchanges enforce monotonic Security Profile intersection
(``intersect_employee_capabilities(from_caps, to_caps)``) so cross-employee
calls can never escalate capabilities beyond either participant.

Zero model or provider identifiers appear here (RFC 0001).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ..db import employee_collab_and_connectors as db_collab
from .ops import ErrorCode, PublicOpError

MAX_QUESTION_HOP_DEPTH = 2


class CollabKind(str, Enum):
    QUESTION = "question"
    HANDOFF = "handoff"
    STATUS = "status"


class CallerTier(str, Enum):
    OPERATOR = "operator"
    MANAGER = "manager"
    PLANNER = "planner"
    WORKER = "worker"


class CollabState(str, Enum):
    OPEN = "open"
    ANSWERED = "answered"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    LOGGED = "logged"


class CollabError(ValueError):
    """Typed validation error for inter-employee collaboration requests."""


class CollabConflictError(CollabError):
    """Raised when a collaboration state transition is illegal (HTTP 409)."""


def parse_collab_kind(value: CollabKind | str) -> CollabKind:
    if isinstance(value, CollabKind):
        return value
    try:
        return CollabKind(str(value).strip().lower())
    except ValueError:
        allowed = ", ".join(item.value for item in CollabKind)
        raise CollabError(f"unsupported collab_kind {value!r}; expected one of: {allowed}") from None


def parse_caller_tier(value: CallerTier | str) -> CallerTier:
    if isinstance(value, CallerTier):
        return value
    try:
        return CallerTier(str(value).strip().lower())
    except ValueError:
        allowed = ", ".join(item.value for item in CallerTier)
        raise CollabError(f"unsupported caller_tier {value!r}; expected one of: {allowed}") from None


def parse_collab_state(value: CollabState | str) -> CollabState:
    if isinstance(value, CollabState):
        return value
    try:
        return CollabState(str(value).strip().lower())
    except ValueError:
        allowed = ", ".join(item.value for item in CollabState)
        raise CollabError(f"unsupported collab state {value!r}; expected one of: {allowed}") from None


def _normalize_caps(caps: Iterable[str] | None) -> frozenset[str]:
    if caps is None:
        return frozenset()
    if isinstance(caps, (str, bytes)):
        raise CollabError("capabilities must be an iterable of capability names, not a string")
    return frozenset(
        cleaned
        for item in caps
        if (cleaned := str(item).strip().lower())
    )


def intersect_employee_capabilities(
    from_caps: Iterable[str] | None,
    to_caps: Iterable[str] | None,
) -> frozenset[str]:
    """Monotonic Security Profile intersection: ``from_caps ∩ to_caps``.

    Guarantees cross-employee collaboration never escalates privileges beyond
    either employee's profile. Wildcard ``"*"`` never grants unenumerated
    capabilities.
    """
    left = _normalize_caps(from_caps)
    right = _normalize_caps(to_caps)
    if not left or not right:
        return frozenset()
    left_explicit = left - {"*"}
    right_explicit = right - {"*"}
    if "*" in left and "*" in right:
        return left_explicit & right_explicit
    if "*" in left:
        return right_explicit
    if "*" in right:
        return left_explicit
    return left_explicit & right_explicit


@dataclass(frozen=True)
class PreparedCollabRequest:
    """Validated collaboration envelope ready for persistence and dispatch."""

    from_manager_id: str
    to_manager_id: str
    collab_kind: CollabKind
    caller_tier: CallerTier
    hop_depth: int
    subject: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    effective_capabilities: tuple[str, ...] = ()
    initial_state: CollabState = CollabState.OPEN
    wakes_target: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_manager_id": self.from_manager_id,
            "to_manager_id": self.to_manager_id,
            "collab_kind": self.collab_kind.value,
            "caller_tier": self.caller_tier.value,
            "hop_depth": self.hop_depth,
            "subject": self.subject,
            "payload": dict(self.payload),
            "effective_capabilities": list(self.effective_capabilities),
            "initial_state": self.initial_state.value,
            "wakes_target": self.wakes_target,
        }


def prepare_collab_request(
    *,
    from_manager_id: str,
    to_manager_id: str,
    collab_kind: CollabKind | str,
    caller_tier: CallerTier | str,
    subject: str,
    hop_depth: int = 0,
    payload: Mapping[str, Any] | None = None,
    from_capabilities: Iterable[str] | None = None,
    to_capabilities: Iterable[str] | None = None,
) -> PreparedCollabRequest:
    """Validate protocol invariants and compute monotonic effective capabilities.

    Raises:
        PublicOpError(ErrorCode.FORBIDDEN): if a ``worker`` attempts ``handoff``.
        CollabError: on invalid arguments, self-question/self-handoff, or hop loop overflow.
    """
    src = (from_manager_id or "").strip()
    dst = (to_manager_id or "").strip()
    cleaned_subject = (subject or "").strip()
    if not src:
        raise CollabError("from_manager_id must be non-empty")
    if not dst:
        raise CollabError("to_manager_id must be non-empty")
    if not cleaned_subject:
        raise CollabError("subject must be non-empty")

    kind = parse_collab_kind(collab_kind)
    tier = parse_caller_tier(caller_tier)

    if type(hop_depth) is not int or hop_depth < 0:
        raise CollabError("hop_depth must be a non-negative integer")

    if payload is not None and not isinstance(payload, Mapping):
        raise CollabError("payload must be a mapping")

    if kind == CollabKind.HANDOFF:
        if tier == CallerTier.WORKER:
            raise PublicOpError(
                ErrorCode.FORBIDDEN,
                "worker tier is forbidden from initiating inter-employee handoff; escalate to manager or operator",
            )
        if src == dst:
            raise CollabError("handoff cannot target the same employee (from_manager_id == to_manager_id)")
        initial_state = CollabState.OPEN
        wakes_target = True
    elif kind == CollabKind.QUESTION:
        if src == dst:
            raise CollabError("question cannot target the same employee (self-question refused)")
        if hop_depth > MAX_QUESTION_HOP_DEPTH:
            raise CollabError(
                f"question hop_depth {hop_depth} exceeds max allowed depth {MAX_QUESTION_HOP_DEPTH}"
            )
        initial_state = CollabState.OPEN
        wakes_target = True
    else:
        # status: direct append-only log, never wakes target LLM (prevents ping-pong loops).
        initial_state = CollabState.LOGGED
        wakes_target = False

    effective_caps = tuple(sorted(intersect_employee_capabilities(from_capabilities, to_capabilities)))
    return PreparedCollabRequest(
        from_manager_id=src,
        to_manager_id=dst,
        collab_kind=kind,
        caller_tier=tier,
        hop_depth=hop_depth,
        subject=cleaned_subject,
        payload=dict(payload or {}),
        effective_capabilities=effective_caps,
        initial_state=initial_state,
        wakes_target=wakes_target,
    )


async def send_collab_request(
    *,
    from_manager_id: str,
    to_manager_id: str,
    collab_kind: CollabKind | str,
    caller_tier: CallerTier | str,
    subject: str,
    hop_depth: int = 0,
    payload: Mapping[str, Any] | None = None,
    from_capabilities: Iterable[str] | None = None,
    to_capabilities: Iterable[str] | None = None,
    collab_id: str | None = None,
    pool=None,
) -> dict[str, Any]:
    """Validate and persist an inter-employee collaboration request."""
    prepared = prepare_collab_request(
        from_manager_id=from_manager_id,
        to_manager_id=to_manager_id,
        collab_kind=collab_kind,
        caller_tier=caller_tier,
        subject=subject,
        hop_depth=hop_depth,
        payload=payload,
        from_capabilities=from_capabilities,
        to_capabilities=to_capabilities,
    )
    persisted = await db_collab.create_collab_request(
        from_manager_id=prepared.from_manager_id,
        to_manager_id=prepared.to_manager_id,
        collab_kind=prepared.collab_kind.value,
        caller_tier=prepared.caller_tier.value,
        hop_depth=prepared.hop_depth,
        subject=prepared.subject,
        payload=prepared.payload,
        effective_capabilities=prepared.effective_capabilities,
        state=prepared.initial_state.value,
        response_text="",
        collab_id=collab_id,
        pool=pool,
    )
    return {
        "request": persisted,
        "wakes_target": prepared.wakes_target,
        "effective_capabilities": list(prepared.effective_capabilities),
    }


_ALLOWED_RESPONSES: Mapping[CollabKind, frozenset[CollabState]] = {
    CollabKind.QUESTION: frozenset({CollabState.ANSWERED, CollabState.REJECTED}),
    CollabKind.HANDOFF: frozenset({CollabState.ACCEPTED, CollabState.REJECTED}),
    CollabKind.STATUS: frozenset(),
}


async def respond_collab_request(
    collab_id: str,
    *,
    state: CollabState | str,
    response_text: str = "",
    pool=None,
) -> dict[str, Any]:
    """Respond to an open ``question`` or ``handoff`` collaboration request."""
    cid = (collab_id or "").strip()
    if not cid:
        raise CollabError("collab_id must be non-empty")
    target_state = parse_collab_state(state)

    existing = await db_collab.get_collab_request(cid, pool=pool)
    if existing is None:
        raise LookupError(f"collaboration request {cid!r} not found")

    current_state = parse_collab_state(existing["state"])
    kind = parse_collab_kind(existing["collab_kind"])
    if current_state != CollabState.OPEN:
        raise CollabConflictError(
            f"collaboration request {cid!r} is already {current_state.value}; only open requests can be answered"
        )
    allowed = _ALLOWED_RESPONSES[kind]
    if target_state not in allowed:
        allowed_text = ", ".join(sorted(item.value for item in allowed)) or "none"
        raise CollabError(
            f"state {target_state.value!r} is not valid for collab_kind {kind.value!r} (allowed: {allowed_text})"
        )

    updated = await db_collab.update_collab_response(
        cid,
        state=target_state.value,
        response_text=(response_text or "").strip(),
        pool=pool,
    )
    if updated is None:
        raise LookupError(f"collaboration request {cid!r} not found")
    return updated


async def complete_delegation_intake(
    collab_id: str,
    *,
    response_text: str = "",
    task_ids: Iterable[str | None] = (),
    failed_error: str | None = None,
    pool=None,
) -> dict[str, Any] | None:
    """Record the outcome of a delegated handoff turn (``accepted`` with created ``task_ids`` or open error)."""
    cid = (collab_id or "").strip()
    if not cid:
        return None
    cleaned_task_ids = sorted({tid.strip() for tid in task_ids if isinstance(tid, str) and tid.strip()})
    summary = (response_text or "").strip()
    if len(summary) > 4000:
        summary = summary[:3999] + "…"
    patch: dict[str, Any] = {
        "task_ids": cleaned_task_ids,
        "intake_completed": failed_error is None,
    }
    if failed_error:
        patch["intake_error"] = str(failed_error)[:500]
        next_state = CollabState.OPEN.value
    else:
        next_state = CollabState.ACCEPTED.value
    try:
        return await db_collab.update_collab_resolution(
            cid,
            state=next_state,
            response_text=summary,
            payload_patch=patch,
            pool=pool,
        )
    except Exception:
        return None
