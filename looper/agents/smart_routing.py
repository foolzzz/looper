"""RFC 0001-compliant deterministic smart tiered model routing.

Routes turns across operator-configured Agent Profile tiers (``fast``,
``standard``, ``deep``) using pure deterministic complexity heuristics with
zero LLM calls and zero hardcoded model or runtime names.

Routing is disabled by default (``enabled = False``) so existing installations
keep identical behavior until an operator explicitly configures tier profiles
and opts in.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal

import asyncpg

from ..db import profile_registry as db_profiles
from ..db import system_settings

SETTING_KEY = "routing.smart_tiers"

TierName = Literal["fast", "standard", "deep"]
ROUTING_TIERS: tuple[TierName, ...] = ("fast", "standard", "deep")

FAST_MAX_CHARS = 180
DEEP_MIN_SPEC_CHARS = 800
DEEP_MIN_FILE_COUNT = 4
MODERATE_MIN_FILE_COUNT = 2

_STACK_TRACE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"traceback\s*\(most recent call last\)", re.IGNORECASE),
    re.compile(r'file\s+"[^"]+",\s+line\s+\d+', re.IGNORECASE),
    re.compile(r"\b(?:panic:|sigsegv|sigabrt|sigbus|segmentation\s+fault)\b", re.IGNORECASE),
    re.compile(r"\b(?:stack\s*trace|unhandled\s*promise\s*rejection|nullpointerexception)\b", re.IGNORECASE),
    re.compile(r"\bgoroutine\s+\d+\s+\[", re.IGNORECASE),
    re.compile(r"^\s*at\s+\S+\([^)]+:\d+(?::\d+)?\)", re.IGNORECASE | re.MULTILINE),
)

_DEEP_KEYWORD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:architect(?:ure|ural)?|refactor(?:ing|ed)?|migrat(?:e|ion|ing)|"
        r"concurren(?:t|cy)|race\s+condition|deadlock|security|vulnerabilit(?:y|ies)|"
        r"root[- ]cause|postmortem|distributed|transaction(?:al)?|atomic(?:ity)?|"
        r"memory\s+leak|performance\s+regression|schema\s+change|redesign)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:架构|重构|迁移|并发|死锁|竞态|安全漏洞|根因)"),
)

_FAST_QUERY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ping|health|status|list|show|ls|summary|summarize|lookup|look\s+up|"
        r"what(?:'s|\s+is)|how\s+many|which|where\s+is|who\s+is|check\s+status|"
        r"get\s+status|version|help)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:状态|列表|汇总|总结|查一下|查看|健康检查)"),
)

_MUTATION_INTENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:implement|write|build|create|fix|patch|modify|update|delete|remove|"
        r"edit|add\s+(?:a|an|new|unit|tests?)|deploy|rewrite)\b",
        re.IGNORECASE,
    ),
    re.compile(r"(?:实现|修复|修改|新增|编写|部署|删除)"),
)

_UNSET: Any = object()


class RoutingTier(str, Enum):
    """Deterministic turn complexity tier."""

    FAST = "fast"
    STANDARD = "standard"
    DEEP = "deep"


class SmartRoutingError(ValueError):
    """Base validation/domain error for smart tiered model routing."""


class UnknownProfileError(SmartRoutingError):
    """Raised when smart routing references one or more unconfigured Agent Profile IDs."""

    def __init__(self, missing_profile_ids: Sequence[str]) -> None:
        self.missing_profile_ids = tuple(missing_profile_ids)
        joined = ", ".join(self.missing_profile_ids)
        super().__init__(f"unknown agent profile id(s): {joined}")


def _normalize_optional_profile_id(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SmartRoutingError(f"{field} must be a non-empty string or null")
    cleaned = value.strip()
    if not cleaned:
        raise SmartRoutingError(f"{field} must be a non-empty string or null")
    if len(cleaned) > 128:
        raise SmartRoutingError(f"{field} exceeds maximum length of 128")
    return cleaned


@dataclass(frozen=True)
class SmartRoutingConfig:
    """Operator-configured Agent Profile bindings for deterministic tiered routing."""

    enabled: bool = False
    fast_profile_id: str | None = None
    standard_profile_id: str | None = None
    deep_profile_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "fast_profile_id": self.fast_profile_id,
            "standard_profile_id": self.standard_profile_id,
            "deep_profile_id": self.deep_profile_id,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SmartRoutingConfig:
        enabled_raw = raw.get("enabled", False)
        if not isinstance(enabled_raw, bool):
            raise SmartRoutingError("enabled must be a boolean")
        return cls(
            enabled=enabled_raw,
            fast_profile_id=_normalize_optional_profile_id(raw.get("fast_profile_id"), "fast_profile_id"),
            standard_profile_id=_normalize_optional_profile_id(raw.get("standard_profile_id"), "standard_profile_id"),
            deep_profile_id=_normalize_optional_profile_id(raw.get("deep_profile_id"), "deep_profile_id"),
        )


@dataclass(frozen=True)
class ComplexityDecision:
    """Deterministic complexity classification for a single turn."""

    tier: TierName
    score: int
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "score": self.score,
            "reasons": list(self.reasons),
        }


def _has_stack_trace_text(text: str) -> bool:
    return any(pattern.search(text) for pattern in _STACK_TRACE_PATTERNS)


def _has_deep_keywords(text: str) -> bool:
    return any(pattern.search(text) for pattern in _DEEP_KEYWORD_PATTERNS)


def _has_fast_query_signal(text: str) -> bool:
    return any(pattern.search(text) for pattern in _FAST_QUERY_PATTERNS)


def _has_mutation_intent(text: str) -> bool:
    return any(pattern.search(text) for pattern in _MUTATION_INTENT_PATTERNS)


def classify_turn_complexity(
    text: str,
    *,
    has_stack_trace: bool = False,
    file_count: int = 0,
    prior_failures: int = 0,
    is_readonly_query: bool = False,
) -> ComplexityDecision:
    """Classify turn complexity into ``fast``, ``standard``, or ``deep`` with zero LLM calls."""
    if not isinstance(text, str):
        raise SmartRoutingError("text must be a string")
    if isinstance(file_count, bool) or not isinstance(file_count, int) or file_count < 0:
        raise SmartRoutingError("file_count must be a non-negative integer")
    if isinstance(prior_failures, bool) or not isinstance(prior_failures, int) or prior_failures < 0:
        raise SmartRoutingError("prior_failures must be a non-negative integer")

    cleaned = text.strip()
    deep_reasons: list[str] = []

    if has_stack_trace or _has_stack_trace_text(cleaned):
        deep_reasons.append("stack_trace_or_crash_signal")
    if prior_failures >= 1:
        deep_reasons.append(f"prior_failures:{prior_failures}")
    if file_count >= DEEP_MIN_FILE_COUNT:
        deep_reasons.append(f"multi_file_scope:{file_count}")
    if _has_deep_keywords(cleaned):
        deep_reasons.append("deep_domain_keywords")
    if len(cleaned) >= DEEP_MIN_SPEC_CHARS:
        deep_reasons.append(f"long_specification:{len(cleaned)}_chars")

    if deep_reasons:
        score = min(100, 70 + 10 * (len(deep_reasons) - 1))
        return ComplexityDecision(tier=RoutingTier.DEEP.value, score=score, reasons=tuple(deep_reasons))

    fast_reasons: list[str] = []
    if len(cleaned) <= FAST_MAX_CHARS and file_count <= 1:
        if is_readonly_query:
            fast_reasons.append("readonly_query")
        if _has_fast_query_signal(cleaned) and (is_readonly_query or not _has_mutation_intent(cleaned)):
            fast_reasons.append("status_or_lookup_query")
        if fast_reasons:
            fast_reasons.append(f"short_prompt:{len(cleaned)}_chars")
            score = 10 if len(cleaned) <= 80 else 20
            return ComplexityDecision(tier=RoutingTier.FAST.value, score=score, reasons=tuple(fast_reasons))

    standard_reasons: list[str] = ["standard_turn"]
    score = 40
    if file_count >= MODERATE_MIN_FILE_COUNT:
        standard_reasons.append(f"moderate_file_scope:{file_count}")
        score += 10
    if len(cleaned) > FAST_MAX_CHARS:
        standard_reasons.append(f"moderate_length:{len(cleaned)}_chars")
        score += 10
    return ComplexityDecision(tier=RoutingTier.STANDARD.value, score=min(65, score), reasons=tuple(standard_reasons))


def resolve_routed_profile(
    config: SmartRoutingConfig,
    decision: ComplexityDecision,
    *,
    fallback_profile_id: str | None = None,
) -> dict[str, Any]:
    """Resolve the effective Agent Profile ID for a complexity decision without hardcoding models.

    When ``config.enabled`` is False, passes through ``fallback_profile_id`` untouched.
    When enabled, selects the configured tier profile and falls back explicitly
    (``deep -> standard -> fallback``, ``fast -> standard -> fallback``,
    ``standard -> fallback``).
    """
    if not config.enabled:
        return {
            "routed": False,
            "tier": decision.tier,
            "profile_id": fallback_profile_id,
            "reason": "disabled",
        }

    tier = decision.tier
    if tier == RoutingTier.DEEP.value:
        if config.deep_profile_id is not None:
            return {
                "routed": True,
                "tier": tier,
                "profile_id": config.deep_profile_id,
                "reason": "tier_match:deep",
            }
        if config.standard_profile_id is not None:
            return {
                "routed": True,
                "tier": tier,
                "profile_id": config.standard_profile_id,
                "reason": "fallback_to_standard",
            }
    elif tier == RoutingTier.FAST.value:
        if config.fast_profile_id is not None:
            return {
                "routed": True,
                "tier": tier,
                "profile_id": config.fast_profile_id,
                "reason": "tier_match:fast",
            }
        if config.standard_profile_id is not None:
            return {
                "routed": True,
                "tier": tier,
                "profile_id": config.standard_profile_id,
                "reason": "fallback_to_standard",
            }
    elif tier == RoutingTier.STANDARD.value:
        if config.standard_profile_id is not None:
            return {
                "routed": True,
                "tier": tier,
                "profile_id": config.standard_profile_id,
                "reason": "tier_match:standard",
            }

    return {
        "routed": False,
        "tier": tier,
        "profile_id": fallback_profile_id,
        "reason": "fallback_unconfigured",
    }


def _decode_config(raw: str | None) -> SmartRoutingConfig:
    if not raw:
        return SmartRoutingConfig()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return SmartRoutingConfig()
    if not isinstance(parsed, Mapping):
        return SmartRoutingConfig()
    try:
        return SmartRoutingConfig.from_mapping(parsed)
    except SmartRoutingError:
        return SmartRoutingConfig()


def _encode_config(config: SmartRoutingConfig) -> str:
    return json.dumps(config.to_dict(), ensure_ascii=False, separators=(",", ":"))


async def _configured_profile_ids(*, pool: asyncpg.Pool | None = None) -> set[str]:
    rows = await db_profiles.list_profiles(pool=pool)
    return {str(row["id"]) for row in rows if isinstance(row, Mapping) and row.get("id")}


async def get_config(*, pool: asyncpg.Pool | None = None) -> SmartRoutingConfig:
    """Read the persisted smart tiered routing configuration from ``system_settings``."""
    stored = await system_settings.get_settings([SETTING_KEY], pool=pool)
    return _decode_config(stored.get(SETTING_KEY))


async def update_config(
    *,
    enabled: Any = _UNSET,
    fast_profile_id: Any = _UNSET,
    standard_profile_id: Any = _UNSET,
    deep_profile_id: Any = _UNSET,
    pool: asyncpg.Pool | None = None,
) -> SmartRoutingConfig:
    """Validate and persist updates to ``system_settings["routing.smart_tiers"]``.

    Every non-null tier profile ID is verified against configured ``agent_profiles`` rows.
    """
    current = await get_config(pool=pool)
    merged: dict[str, Any] = current.to_dict()
    if enabled is not _UNSET:
        merged["enabled"] = enabled
    if fast_profile_id is not _UNSET:
        merged["fast_profile_id"] = fast_profile_id
    if standard_profile_id is not _UNSET:
        merged["standard_profile_id"] = standard_profile_id
    if deep_profile_id is not _UNSET:
        merged["deep_profile_id"] = deep_profile_id

    candidate = SmartRoutingConfig.from_mapping(merged)

    referenced: list[str] = []
    for pid in (candidate.fast_profile_id, candidate.standard_profile_id, candidate.deep_profile_id):
        if pid is not None and pid not in referenced:
            referenced.append(pid)

    if referenced:
        known_ids = await _configured_profile_ids(pool=pool)
        missing = [pid for pid in referenced if pid not in known_ids]
        if missing:
            raise UnknownProfileError(missing)

    await system_settings.put_settings({SETTING_KEY: _encode_config(candidate)}, pool=pool)
    return candidate
