"""Shared deterministic anti-echo, anti-loop, and capability guards for cross-Bot collaboration.

Owned by Track A and designed for read-only reuse by Track B (Bot Group Rooms) and
Track D (Zero-LLM Eval CI Gate).

Zero model or provider identifiers appear here (RFC 0001). All checks are pure,
deterministic, and free of network or database dependencies.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .employee_collab import CallerTier, intersect_employee_capabilities, parse_caller_tier
from .ops import ErrorCode, PublicOpError

logger = logging.getLogger(__name__)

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
_UNCLOSED_INLINE_FENCE_RE = re.compile(r"(?:```|~~~)[\s\S]*$")
_FENCE_OPEN_LINE_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_EMAIL_PRECEDING_CHAR_RE = re.compile(r"[A-Za-z0-9._+-]")
_ASCII_TOKEN_CHAR_RE = re.compile(r"[A-Za-z0-9._-]")
_ASCII_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")
_GENERIC_MENTION_AT_POS_RE = re.compile(
    r"([A-Za-z0-9][A-Za-z0-9._-]{0,79}|[^\s@,，。；：！!？?()（）\[\]{}<>`'\"/\\]{1,80})"
)
_MENTION_TRAILING_PUNCT = ".,:;!?)]}，。；：！？）》】"
_LEADING_MENTIONS_RE = re.compile(r"(?:(?<![A-Za-z0-9._+-])@[A-Za-z0-9][A-Za-z0-9._-]{0,79}[\s,:：，]*)+")
_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9._+-])@([A-Za-z0-9][A-Za-z0-9._-]{0,79}|[^\s@,，。；：！!？?()（）\[\]{}<>`'\"/\\]{1,80})"
)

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

# Extra tokens that remain after stripping polite-ack phrases and punctuation; if ANY
# non-ack substantive text remains (including short failure/stop directives such as
# "测试失败", "别合并", or "FAILED"), do NOT treat it as a pure ack echo.
_PURE_ACK_STRIP_RE = re.compile(
    r"(?:(?<![A-Za-z0-9._+-])@(?:[A-Za-z0-9][A-Za-z0-9._-]{0,79}|[^\s@,，。；：！!？?()（）\[\]{}<>`'\"/\\]{1,80})|"
    r"\bno\s+(?:reply|response|further\s+(?:reply|action|response))\s*(?:needed|required)?\b|"
    r"\b(?:acknowledged|ack|confirmed|aligned|settled|concluded|thread\s+closed|lgtm|thanks|thank\s+you|"
    r"thx|ty|ok|okay|got\s+it|noted|roger|copy\s+that|sounds\s+good|will\s+do|cheers|all\s+good|appreciate\s+it|np|"
    r"no\s+problem|sure|yep|yeah|yes|done|great|nice|awesome|cool|perfect)\b|"
    r"(?:收到|谢谢|多谢|感谢|好的|好哒|明白了|明白|了解|知道了|已对齐|已确认|确认结案|讨论结案|"
    r"已结案|无需再回复|不用再回复|不用回复|无需回复|已收尾|无后续问题|无遗留分歧|辛苦了|辛苦|太好了|没问题|好嘞|嗯嗯|嗯)|"
    r"[\s,.;:!~，。；：！～、/\\|()\[\]{}\-_+`'\"👍👌🙏✅🎉]+)",
    re.IGNORECASE,
)


def strip_code_segments(body: str) -> str:
    """Remove fenced code blocks (including unclosed fences running to EOF) and inline code."""
    if not body:
        return ""
    kept_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in body.splitlines(keepends=True):
        if fence_char is not None:
            close_match = re.match(rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$", line)
            if close_match:
                fence_char = None
                fence_len = 0
            kept_lines.append(" ")
            continue
        open_match = _FENCE_OPEN_LINE_RE.match(line)
        if open_match:
            marker = open_match.group(1)
            rest = open_match.group(2)
            # A backtick fence cannot contain backticks in its info string (that is inline code).
            if not (marker[0] == "`" and "`" in rest):
                fence_char = marker[0]
                fence_len = len(marker)
                kept_lines.append(" ")
                continue
        kept_lines.append(line)
    cleaned = "".join(kept_lines)
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _UNCLOSED_INLINE_FENCE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    return cleaned


def is_polite_ack_echo(body: str) -> bool:
    """Return True when ``body`` is a short pure polite ack/thanks/closing sign-off.

    Returns False when ``body`` contains any question mark (``?`` / ``？``), an actionable
    request, exceeds ``MAX_POLITE_ACK_CHARS``, or carries any substantive non-ack text
    beyond acknowledgements, punctuation, and optional ``@mentions``.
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
    # Strip mentions, polite-ack tokens, and punctuation. Only treat as pure ack echo
    # when zero substantive characters remain.
    remainder = _PURE_ACK_STRIP_RE.sub("", cleaned).strip()
    return len(remainder) == 0


def has_substantive_question(body: str) -> bool:
    """Return True when ``body`` asks a question or makes an actionable request."""
    cleaned = (body or "").strip()
    if not cleaned:
        return False
    if "?" in cleaned or "？" in cleaned:
        return True
    return bool(_ACTIONABLE_REQUEST_RE.search(cleaned))


def _alias_boundary_ok(cleaned: str, alias: str, end_pos: int) -> bool:
    """Check whether ``alias`` matched at ``cleaned[start:end_pos]`` ends on a valid boundary."""
    if end_pos >= len(cleaned):
        return True
    next_ch = cleaned[end_pos]
    last_ch = alias[-1]
    if _ASCII_WORD_CHAR_RE.match(last_ch):
        return _ASCII_TOKEN_CHAR_RE.match(next_ch) is None
    return True


def extract_mentions(body: str, *, known_aliases: Iterable[str] | None = None) -> list[str]:
    """Extract deduplicated ``@mention`` tokens from ``body``, ignoring code blocks, inline code, and emails.

    When ``known_aliases`` is provided, performs longest case-insensitive boundary-checked
    matching against known room/bot names and aliases (including CJK and multi-word names)
    before falling back to generic ``@token`` extraction.
    """
    if not body:
        return []
    cleaned = strip_code_segments(body)
    found: list[str] = []
    seen: set[str] = set()

    sorted_aliases: list[tuple[str, str]] = []
    if known_aliases is not None:
        dedup_aliases: dict[str, str] = {}
        for raw in known_aliases:
            clean_alias = str(raw or "").strip()
            if clean_alias:
                dedup_aliases.setdefault(clean_alias.lower(), clean_alias)
        sorted_aliases = sorted(dedup_aliases.items(), key=lambda item: len(item[0]), reverse=True)

    lower_cleaned = cleaned.lower()
    idx = 0
    length = len(cleaned)
    while idx < length:
        at_pos = cleaned.find("@", idx)
        if at_pos < 0:
            break
        if at_pos > 0 and _EMAIL_PRECEDING_CHAR_RE.match(cleaned[at_pos - 1]):
            idx = at_pos + 1
            continue
        start = at_pos + 1
        matched_token: str | None = None
        matched_end = start

        if sorted_aliases:
            for alias_lower, alias_orig in sorted_aliases:
                end_pos = start + len(alias_lower)
                if end_pos <= length and lower_cleaned[start:end_pos] == alias_lower:
                    if _alias_boundary_ok(cleaned, alias_orig, end_pos):
                        matched_token = alias_orig
                        matched_end = end_pos
                        break

        if matched_token is None:
            generic = _GENERIC_MENTION_AT_POS_RE.match(cleaned, start)
            if generic:
                raw_tok = generic.group(1).strip().rstrip(_MENTION_TRAILING_PUNCT)
                if raw_tok:
                    matched_token = raw_tok
                    matched_end = start + len(raw_tok)

        if matched_token:
            dedup_key = matched_token.lower()
            if dedup_key not in seen:
                seen.add(dedup_key)
                found.append(matched_token)
            idx = max(matched_end, at_pos + 1)
        else:
            idx = at_pos + 1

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
    """In-memory per-bot sliding-window rate limiter shared by Bot Mail and Bot Rooms.

    Preserves all active key buckets when at capacity by routing unseen keys through a
    bounded shared overflow bucket instead of evicting unexpired buckets.
    """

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
        self._overflow: deque[float] = deque()
        self.overflow_events: int = 0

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
                # Never evict active unexpired buckets; apply shared overflow limiting instead.
                self.overflow_events += 1
                while self._overflow and self._overflow[0] <= cutoff:
                    self._overflow.popleft()
                if len(self._overflow) >= self._max:
                    retry_after = max(1, math.ceil(self._overflow[0] + self._window - now))
                    return False, retry_after
                if self.overflow_events == 1 or self.overflow_events % 100 == 0:
                    logger.warning(
                        "bot_collab_rate_limiter_capacity_saturated active_keys=%d max_keys=%d overflow_events=%d",
                        len(self._hits),
                        self._max_keys,
                        self.overflow_events,
                    )
                self._overflow.append(now)
                return True, 0
            bucket = deque()
            self._hits[key] = bucket

        bucket.append(now)
        return True, 0

    def reset(self) -> None:
        self._hits.clear()
        self._overflow.clear()
        self.overflow_events = 0
