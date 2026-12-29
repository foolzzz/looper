"""Shared deterministic anti-echo, anti-loop, and capability guards for cross-Bot collaboration.

Owned by Track A and designed for read-only reuse by Track B (Bot Group Rooms) and
Track D (Zero-LLM Eval CI Gate).

Zero model or provider identifiers appear here (RFC 0001). All checks are pure,
deterministic, and free of network or database dependencies.
"""

from __future__ import annotations

import math
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .employee_collab import CallerTier, intersect_employee_capabilities, parse_caller_tier
from .ops import ErrorCode, PublicOpError

DEFAULT_MAX_HOPS = 3
MIN_MAX_HOPS = 1
MAX_MAX_HOPS = 10

MAX_SUBJECT_CHARS = 200
MAX_BODY_CHARS = 16_000
MAX_IDEMPOTENCY_KEY_CHARS = 128
MAX_POLITE_ACK_CHARS = 200

VALID_MAIL_SEND_KINDS: frozenset[str] = frozenset({"question", "handoff"})
VALID_MAIL_MESSAGE_KINDS: frozenset[str] = frozenset({"question", "handoff", "reply"})
VALID_MAIL_THREAD_STATUSES: frozenset[str] = frozenset({
    "open",
    "answered",
    "accepted",
    "closed",
    "circuit_broken",
})
TERMINAL_MAIL_THREAD_STATUSES: frozenset[str] = frozenset({"closed", "circuit_broken"})

WAKE_SUPPRESSED_POLITE_ACK = "polite_ack_echo"
WAKE_SUPPRESSED_HOP_LIMIT = "hop_limit_reached"
WAKE_SUPPRESSED_THREAD_CLOSED = "thread_closed"
WAKE_SUPPRESSED_HANDOFF_TERMINAL = "handoff_terminal"

_FENCED_CODE_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_LEADING_MENTIONS_RE = re.compile(r"(?:(?<![A-Za-z0-9._+-])@[A-Za-z0-9][A-Za-z0-9._-]{0,79}[\s,:：，]*)+")
_MENTION_RE = re.compile(r"(?<![A-Za-z0-9._+-])@([A-Za-z0-9][A-Za-z0-9._-]{0,79})")

# Aligned with room.py PR #2704 closing-ack guard and extended with common short acks
# ("ok", "got it", "noted", "roger", "copy that", "好的", "明白了", "了解", "知道了", "多谢", "感谢").
_POLITE_ACK_RE = re.compile(
    r"(?:\bno\s+(?:reply|response|further\s+(?:reply|action|response))\s*(?:needed|required)?\b|"
    r"\b(?:acknowledged|ack|confirmed|aligned|settled|concluded|thread\s+closed|lgtm|thanks|thank\s+you|"
    r"thx|ty|ok|okay|got\s+it|noted|roger|copy\s+that|sounds\s+good|will\s+do|cheers)\b|"
    r"(?:收到|谢谢|多谢|感谢|好的|好哒|明白了|明白|了解|知道了|已对齐|已确认|确认结案|讨论结案|"
    r"已结案|无需再回复|不用再回复|不用回复|无需回复|已收尾|无后续问题|无遗留分歧))",
    re.IGNORECASE,
)

_ACTIONABLE_REQUEST_RE = re.compile(
    r"(?:\b(?:please\s+(?:fix|check|update|investigate|verify|clarify|confirm|review|run|share|send|help|look)|"
    r"could\s+you|can\s+you|would\s+you|blocker|disagree|conflict|still\s+failing|reopen|need\s+your|waiting\s+on)\b|"
    r"(?:请(?:修改|排查|确认|核实|检查|修复|帮忙|看一下|补充|提供|回复|处理)|仍有分歧|阻塞|重新打开|需要修改|麻烦(?:看|帮|确认|查)))",
    re.IGNORECASE,
)

# Extra tokens that remain after stripping polite-ack phrases and punctuation; if substantial
# non-ack prose remains (e.g. a real answer to a question), do NOT treat it as a pure ack echo.
_PURE_ACK_STRIP_RE = re.compile(
    r"(?:(?<![A-Za-z0-9._+-])@[A-Za-z0-9][A-Za-z0-9._-]{0,79}|"
    r"\bno\s+(?:reply|response|further\s+(?:reply|action|response))\s*(?:needed|required)?\b|"
    r"\b(?:acknowledged|ack|confirmed|aligned|settled|concluded|thread\s+closed|lgtm|thanks|thank\s+you|"
    r"thx|ty|ok|okay|got\s+it|noted|roger|copy\s+that|sounds\s+good|will\s+do|cheers|all\s+good|appreciate\s+it|np|"
    r"no\s+problem|sure|yep|yeah|yes|done|great|nice|awesome|cool|perfect)\b|"
    r"(?:收到|谢谢|多谢|感谢|好的|好哒|明白了|明白|了解|知道了|已对齐|已确认|确认结案|讨论结案|"
    r"已结案|无需再回复|不用再回复|不用回复|无需回复|已收尾|无后续问题|无遗留分歧|辛苦了|辛苦|太好了|没问题|好嘞|嗯嗯|嗯)|"
    r"[\s,.;:!~，。；：！～、/\\|()\[\]{}\-_+`'\"👍👌🙏✅🎉]+)",
    re.IGNORECASE,
)


def is_polite_ack_echo(body: str) -> bool:
    """Return True when ``body`` is a short pure polite ack/thanks/closing sign-off.

    Returns False when ``body`` contains any question mark (``?`` / ``？``), an actionable
    request, exceeds ``MAX_POLITE_ACK_CHARS``, or carries substantive non-ack content beyond
    short acknowledgements and optional ``@mentions``.
    """
    cleaned = (body or "").strip()
    if not cleaned or len(cleaned) > MAX_POLITE_ACK_CHARS:
        return False
    if "?" in cleaned or "？" in cleaned:
        return False
    if _ACTIONABLE_REQUEST_RE.search(cleaned):
        return False
    if not _POLITE_ACK_RE.search(cleaned):
        return False
    # Strip mentions, polite-ack tokens, and punctuation. If meaningful substantive text
    # remains (e.g., "Thanks! The root cause is in migration 2940..."), it is NOT a pure ack.
    remainder = _PURE_ACK_STRIP_RE.sub("", cleaned).strip()
    return len(remainder) <= 6


def has_substantive_question(body: str) -> bool:
    """Return True when ``body`` asks a question or makes an actionable request."""
    cleaned = (body or "").strip()
    if not cleaned:
        return False
    if "?" in cleaned or "？" in cleaned:
        return True
    return bool(_ACTIONABLE_REQUEST_RE.search(cleaned))


def extract_mentions(body: str) -> list[str]:
    """Extract deduplicated ``@mention`` tokens from ``body``, ignoring code blocks, inline code, and emails."""
    if not body:
        return []
    cleaned = _FENCED_CODE_RE.sub(" ", body)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    found: list[str] = []
    seen: set[str] = set()
    for match in _MENTION_RE.finditer(cleaned):
        token = match.group(1).strip().rstrip(".,:;!?)]}")
        if not token or token in seen:
            continue
        seen.add(token)
        found.append(token)
    return found


def clamp_max_hops(value: int | None, *, default: int = DEFAULT_MAX_HOPS) -> int:
    """Validate and return ``max_hops`` within ``[MIN_MAX_HOPS, MAX_MAX_HOPS]``."""
    if value is None:
        return default
    if type(value) is not int or value < MIN_MAX_HOPS or value > MAX_MAX_HOPS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"max_hops must be an integer between {MIN_MAX_HOPS} and {MAX_MAX_HOPS}",
            details={"reason": "invalid_max_hops"},
        )
    return value


def validate_no_self_send(from_bot_id: str, to_bot_id: str) -> tuple[str, str]:
    """Ensure ``from_bot_id`` and ``to_bot_id`` are non-empty and distinct."""
    src = (from_bot_id or "").strip()
    dst = (to_bot_id or "").strip()
    if not src:
        raise PublicOpError(ErrorCode.INVALID, "from_bot_id must be non-empty", details={"reason": "invalid_from_bot"})
    if not dst:
        raise PublicOpError(ErrorCode.INVALID, "to_bot_id must be non-empty", details={"reason": "invalid_to_bot"})
    if src == dst:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"self-mail is forbidden: bot {src!r} cannot send mail to itself",
            details={"reason": "self_mail_forbidden"},
        )
    return src, dst


def validate_mail_send_kind(kind: str) -> str:
    """Enforce tri-state separation: only ``question`` and ``handoff`` may be mailed.

    ``status`` NEVER wakes via Bot Mail and is rejected with ``400 INVALID``
    (``reason='status_never_mailed_use_work_item'``).
    """
    normalized = (kind or "").strip().lower()
    if normalized == "status":
        raise PublicOpError(
            ErrorCode.INVALID,
            "status updates must never be sent via Bot Mail; record status on the linked Work Item comment "
            "and let peers read it via looper_bot_work_item_read",
            details={"reason": "status_never_mailed_use_work_item"},
        )
    if normalized not in VALID_MAIL_SEND_KINDS:
        allowed = ", ".join(sorted(VALID_MAIL_SEND_KINDS))
        raise PublicOpError(
            ErrorCode.INVALID,
            f"unsupported mail kind {kind!r}; expected one of: {allowed}",
            details={"reason": "invalid_mail_kind"},
        )
    return normalized


def validate_handoff_caller_tier(kind: str, caller_tier: CallerTier | str) -> CallerTier:
    """Reject ``worker`` tier from initiating ``handoff`` with ``403 FORBIDDEN``."""
    try:
        tier = parse_caller_tier(caller_tier)
    except Exception as exc:
        raise PublicOpError(ErrorCode.INVALID, str(exc), details={"reason": "invalid_caller_tier"}) from None
    if kind == "handoff" and tier == CallerTier.WORKER:
        raise PublicOpError(
            ErrorCode.FORBIDDEN,
            "worker tier is forbidden from initiating bot mail handoff; escalate to manager or operator",
            details={"reason": "worker_handoff_forbidden"},
        )
    return tier


def validate_subject(subject: str) -> str:
    cleaned = (subject or "").strip()
    if not cleaned or len(cleaned) > MAX_SUBJECT_CHARS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"subject must be between 1 and {MAX_SUBJECT_CHARS} characters",
            details={"reason": "invalid_subject"},
        )
    return cleaned


def validate_body(body: str) -> str:
    cleaned = (body or "").strip()
    if not cleaned or len(cleaned) > MAX_BODY_CHARS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"body must be between 1 and {MAX_BODY_CHARS} characters",
            details={"reason": "invalid_body"},
        )
    return cleaned


def validate_idempotency_key(key: str | None) -> str | None:
    if key is None:
        return None
    cleaned = str(key).strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise PublicOpError(
            ErrorCode.INVALID,
            f"idempotency_key must be at most {MAX_IDEMPOTENCY_KEY_CHARS} characters",
            details={"reason": "invalid_idempotency_key"},
        )
    return cleaned


@dataclass(frozen=True)
class HopDecision:
    allowed: bool
    next_hop: int
    circuit_broken: bool
    wake_suppressed_reason: str | None = None


def evaluate_hop_limit(current_hop_count: int, max_hops: int) -> HopDecision:
    """Check whether incrementing ``current_hop_count`` stays within ``max_hops``."""
    next_hop = int(current_hop_count) + 1
    if next_hop > int(max_hops):
        return HopDecision(
            allowed=False,
            next_hop=next_hop,
            circuit_broken=True,
            wake_suppressed_reason=WAKE_SUPPRESSED_HOP_LIMIT,
        )
    return HopDecision(allowed=True, next_hop=next_hop, circuit_broken=False, wake_suppressed_reason=None)


def compute_effective_capabilities(
    from_capabilities: Iterable[str] | None,
    to_capabilities: Iterable[str] | None,
) -> list[str]:
    """Return sorted monotonic capability intersection ``from_caps ∩ to_caps``."""
    return sorted(intersect_employee_capabilities(from_capabilities, to_capabilities))


class BotCollabRateLimiter:
    """In-memory per-bot sliding-window rate limiter shared by Bot Mail and Bot Rooms."""

    def __init__(
        self,
        *,
        max_per_window: int = 30,
        window_seconds: float = 60.0,
        max_keys: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max = max(1, int(max_per_window))
        self._window = float(window_seconds)
        self._max_keys = max(16, int(max_keys))
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """Return ``(allowed, retry_after_seconds)``."""
        now = self._clock()
        cutoff = now - self._window
        bucket = self._hits.get(key)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                self._hits.pop(key, None)
                bucket = None

        if bucket is not None and len(bucket) >= self._max:
            retry_after = max(1, math.ceil(bucket[0] + self._window - now))
            return False, retry_after

        if bucket is None:
            if len(self._hits) >= self._max_keys:
                stale = [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]
                for k in stale:
                    self._hits.pop(k, None)
            if len(self._hits) >= self._max_keys:
                self._hits.pop(next(iter(self._hits)), None)
            bucket = deque()
            self._hits[key] = bucket

        bucket.append(now)
        return True, 0

    def reset(self) -> None:
        self._hits.clear()
