"""RFC 0001-compliant deterministic smart tiered model routing.

Routes turns across operator-configured Agent Profile tiers (``fast``,
``standard``, ``deep``) using pure deterministic complexity heuristics,
project opt-in canary rollout, phase locking, and an anti-cost-inversion
circuit breaker with zero LLM calls and zero hardcoded model or runtime names.

Routing is disabled by default (``enabled = False``, ``rollout_percent = 0``)
so existing installations keep identical behavior until an operator explicitly
configures compatible tier profiles and opts in.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal

import asyncpg

from ..db import profile_registry as db_profiles
from ..db import system_settings

SETTING_KEY = "routing.smart_tiers"

TierName = Literal["fast", "standard", "deep"]
ROUTING_TIERS: tuple[TierName, ...] = ("fast", "standard", "deep")

DEFAULT_ALLOW_FAST_PHASES: tuple[str, ...] = (
    "read_code",
    "run_command",
    "boilerplate_edit",
    "status_lookup",
)
DEFAULT_LOCK_DEEP_PHASES: tuple[str, ...] = (
    "plan_decompose",
    "diagnosis",
    "final_review",
    "security_or_migration",
)

FAST_MAX_CHARS = 500
DEEP_MIN_SPEC_CHARS = 800
DEEP_MIN_FILE_COUNT = 4
MODERATE_MIN_FILE_COUNT = 2

_INJECTED_CONTEXT_TAGS: tuple[str, ...] = (
    "matched_playbooks",
    "system-reminder",
    "system_context",
    "resume_brief",
    "project_knowledge",
    "memory_lessons",
    "memory_context",
    "operational_memory",
    "playbook_directory",
    "bound_project_docs",
    "context_receipts",
)
_INJECTED_TAGS_ALT = "|".join(re.escape(tag) for tag in _INJECTED_CONTEXT_TAGS)
_INJECTED_PAIRED_RE = re.compile(
    rf"<(?P<tag>{_INJECTED_TAGS_ALT})(?:\s[^>]*)?>.*?</(?P=tag)>",
    re.IGNORECASE | re.DOTALL,
)
_INJECTED_UNCLOSED_RE = re.compile(
    rf"<(?:{_INJECTED_TAGS_ALT})(?:\s[^>]*)?>.*$",
    re.IGNORECASE | re.DOTALL,
)

_PHASE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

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
    re.compile(r"(?:状态|列表|汇总|总结|查一下|查看|查询|巡检|统计|概况|进展|健康检查)"),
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


class IncompatibleProfileError(SmartRoutingError):
    """Raised when smart routing references an Agent Profile incompatible with RFC 0001 checks."""

    def __init__(self, profile_id: str, reasons: Sequence[str]) -> None:
        self.profile_id = profile_id
        self.reasons = tuple(reasons)
        joined = ", ".join(self.reasons)
        super().__init__(f"incompatible agent profile {profile_id!r}: {joined}")


def _normalize_optional_profile_id(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SmartRoutingError(f"{field_name} must be a non-empty string or null")
    cleaned = value.strip()
    if not cleaned:
        raise SmartRoutingError(f"{field_name} must be a non-empty string or null")
    if len(cleaned) > 128:
        raise SmartRoutingError(f"{field_name} exceeds maximum length of 128")
    return cleaned


def _normalize_int_range(value: Any, field_name: str, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SmartRoutingError(f"{field_name} must be an integer between {minimum} and {maximum}")
    if value < minimum or value > maximum:
        raise SmartRoutingError(f"{field_name} must be between {minimum} and {maximum}")
    return value


def _normalize_float_range(value: Any, field_name: str, *, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SmartRoutingError(f"{field_name} must be a number between {minimum} and {maximum}")
    numeric = float(value)
    if numeric < minimum or numeric > maximum:
        raise SmartRoutingError(f"{field_name} must be between {minimum} and {maximum}")
    return numeric


def _normalize_phase_list(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise SmartRoutingError(f"{field_name} must be a list of phase names")
    seen: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _PHASE_NAME_RE.match(item.strip()):
            raise SmartRoutingError(f"{field_name} contains invalid phase name: {item!r}")
        cleaned = item.strip()
        if cleaned not in seen:
            seen.append(cleaned)
    return tuple(seen)


@dataclass(frozen=True)
class ProjectRoutingOptIn:
    """Per-project opt-in canary override for smart tiered routing."""

    enabled: bool = True
    rollout_percent: int = 0
    fast_profile_id: str | None = None
    deep_profile_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "rollout_percent": self.rollout_percent,
            "fast_profile_id": self.fast_profile_id,
            "deep_profile_id": self.deep_profile_id,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, project_id: str) -> ProjectRoutingOptIn:
        if not isinstance(raw, Mapping):
            raise SmartRoutingError(f"project_opt_in[{project_id!r}] must be an object")
        enabled_raw = raw.get("enabled", True)
        if not isinstance(enabled_raw, bool):
            raise SmartRoutingError(f"project_opt_in[{project_id!r}].enabled must be a boolean")
        rollout = _normalize_int_range(
            raw.get("rollout_percent", 0),
            f"project_opt_in[{project_id!r}].rollout_percent",
            minimum=0,
            maximum=100,
        )
        return cls(
            enabled=enabled_raw,
            rollout_percent=rollout,
            fast_profile_id=_normalize_optional_profile_id(
                raw.get("fast_profile_id"),
                f"project_opt_in[{project_id!r}].fast_profile_id",
            ),
            deep_profile_id=_normalize_optional_profile_id(
                raw.get("deep_profile_id"),
                f"project_opt_in[{project_id!r}].deep_profile_id",
            ),
        )


@dataclass(frozen=True)
class PhasePolicy:
    """Phase allow/lock lists controlling which phases may use fast vs locked deep tiers."""

    allow_fast_phases: tuple[str, ...] = DEFAULT_ALLOW_FAST_PHASES
    lock_deep_phases: tuple[str, ...] = DEFAULT_LOCK_DEEP_PHASES

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_fast_phases": list(self.allow_fast_phases),
            "lock_deep_phases": list(self.lock_deep_phases),
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> PhasePolicy:
        if not isinstance(raw, Mapping):
            raise SmartRoutingError("phase_policy must be an object")
        allow_fast = (
            _normalize_phase_list(raw["allow_fast_phases"], "phase_policy.allow_fast_phases")
            if "allow_fast_phases" in raw
            else DEFAULT_ALLOW_FAST_PHASES
        )
        lock_deep = (
            _normalize_phase_list(raw["lock_deep_phases"], "phase_policy.lock_deep_phases")
            if "lock_deep_phases" in raw
            else DEFAULT_LOCK_DEEP_PHASES
        )
        overlap = set(allow_fast) & set(lock_deep)
        if overlap:
            joined = ", ".join(sorted(overlap))
            raise SmartRoutingError(f"phase_policy overlap between allow_fast_phases and lock_deep_phases: {joined}")
        return cls(allow_fast_phases=allow_fast, lock_deep_phases=lock_deep)


@dataclass(frozen=True)
class CircuitBreakerConfig:
    """Thresholds for the anti-cost-inversion routing circuit breaker."""

    enabled: bool = True
    window_days: int = 14
    min_samples: int = 10
    max_retry_rate_delta: float = 0.10
    max_first_pass_drop: float = 0.10
    max_cost_inversion_ratio: float = 1.05
    cooldown_hours: int = 24

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "window_days": self.window_days,
            "min_samples": self.min_samples,
            "max_retry_rate_delta": self.max_retry_rate_delta,
            "max_first_pass_drop": self.max_first_pass_drop,
            "max_cost_inversion_ratio": self.max_cost_inversion_ratio,
            "cooldown_hours": self.cooldown_hours,
        }

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> CircuitBreakerConfig:
        if not isinstance(raw, Mapping):
            raise SmartRoutingError("circuit_breaker must be an object")
        enabled_raw = raw.get("enabled", True)
        if not isinstance(enabled_raw, bool):
            raise SmartRoutingError("circuit_breaker.enabled must be a boolean")
        return cls(
            enabled=enabled_raw,
            window_days=_normalize_int_range(
                raw.get("window_days", 14),
                "circuit_breaker.window_days",
                minimum=1,
                maximum=90,
            ),
            min_samples=_normalize_int_range(
                raw.get("min_samples", 10),
                "circuit_breaker.min_samples",
                minimum=1,
                maximum=10_000,
            ),
            max_retry_rate_delta=_normalize_float_range(
                raw.get("max_retry_rate_delta", 0.10),
                "circuit_breaker.max_retry_rate_delta",
                minimum=0.0,
                maximum=1.0,
            ),
            max_first_pass_drop=_normalize_float_range(
                raw.get("max_first_pass_drop", 0.10),
                "circuit_breaker.max_first_pass_drop",
                minimum=0.0,
                maximum=1.0,
            ),
            max_cost_inversion_ratio=_normalize_float_range(
                raw.get("max_cost_inversion_ratio", 1.05),
                "circuit_breaker.max_cost_inversion_ratio",
                minimum=1.0,
                maximum=10.0,
            ),
            cooldown_hours=_normalize_int_range(
                raw.get("cooldown_hours", 24),
                "circuit_breaker.cooldown_hours",
                minimum=1,
                maximum=720,
            ),
        )


def _normalize_project_opt_in(raw: Any) -> Mapping[str, ProjectRoutingOptIn]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, Mapping):
        raise SmartRoutingError("project_opt_in must be an object keyed by project_id")
    normalized: dict[str, ProjectRoutingOptIn] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip() or len(key.strip()) > 128:
            raise SmartRoutingError(f"project_opt_in contains invalid project_id: {key!r}")
        pid = key.strip()
        if isinstance(value, ProjectRoutingOptIn):
            normalized[pid] = value
        else:
            normalized[pid] = ProjectRoutingOptIn.from_mapping(value, project_id=pid)
    return MappingProxyType(normalized)


@dataclass(frozen=True)
class SmartRoutingConfig:
    """Operator-configured Agent Profile bindings and canary/circuit policy for tiered routing."""

    enabled: bool = False
    rollout_percent: int = 0
    allow_upgrade: bool = False
    fast_profile_id: str | None = None
    standard_profile_id: str | None = None
    deep_profile_id: str | None = None
    project_opt_in: Mapping[str, ProjectRoutingOptIn] = field(default_factory=lambda: MappingProxyType({}))
    phase_policy: PhasePolicy = field(default_factory=PhasePolicy)
    circuit_breaker: CircuitBreakerConfig = field(default_factory=CircuitBreakerConfig)

    def __post_init__(self) -> None:
        if not isinstance(self.project_opt_in, MappingProxyType):
            object.__setattr__(self, "project_opt_in", _normalize_project_opt_in(self.project_opt_in))

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "rollout_percent": self.rollout_percent,
            "allow_upgrade": self.allow_upgrade,
            "fast_profile_id": self.fast_profile_id,
            "standard_profile_id": self.standard_profile_id,
            "deep_profile_id": self.deep_profile_id,
            "project_opt_in": {pid: opt.to_dict() for pid, opt in sorted(self.project_opt_in.items())},
            "phase_policy": self.phase_policy.to_dict(),
            "circuit_breaker": self.circuit_breaker.to_dict(),
        }

    def referenced_profile_ids(self) -> tuple[str, ...]:
        """Return every distinct non-null Agent Profile ID referenced in global or project opt-in config."""
        ids: list[str] = []
        for pid in (self.fast_profile_id, self.standard_profile_id, self.deep_profile_id):
            if pid is not None and pid not in ids:
                ids.append(pid)
        for opt in self.project_opt_in.values():
            for pid in (opt.fast_profile_id, opt.deep_profile_id):
                if pid is not None and pid not in ids:
                    ids.append(pid)
        return tuple(ids)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SmartRoutingConfig:
        enabled_raw = raw.get("enabled", False)
        if not isinstance(enabled_raw, bool):
            raise SmartRoutingError("enabled must be a boolean")
        allow_upgrade_raw = raw.get("allow_upgrade", False)
        if not isinstance(allow_upgrade_raw, bool):
            raise SmartRoutingError("allow_upgrade must be a boolean")
        rollout_raw = raw.get("rollout_percent", 0)
        rollout_percent = _normalize_int_range(rollout_raw, "rollout_percent", minimum=0, maximum=100)
        project_opt_in = _normalize_project_opt_in(raw.get("project_opt_in"))
        phase_policy = (
            PhasePolicy.from_mapping(raw["phase_policy"])
            if raw.get("phase_policy") is not None
            else PhasePolicy()
        )
        circuit_breaker = (
            CircuitBreakerConfig.from_mapping(raw["circuit_breaker"])
            if raw.get("circuit_breaker") is not None
            else CircuitBreakerConfig()
        )
        return cls(
            enabled=enabled_raw,
            rollout_percent=rollout_percent,
            allow_upgrade=allow_upgrade_raw,
            fast_profile_id=_normalize_optional_profile_id(raw.get("fast_profile_id"), "fast_profile_id"),
            standard_profile_id=_normalize_optional_profile_id(raw.get("standard_profile_id"), "standard_profile_id"),
            deep_profile_id=_normalize_optional_profile_id(raw.get("deep_profile_id"), "deep_profile_id"),
            project_opt_in=project_opt_in,
            phase_policy=phase_policy,
            circuit_breaker=circuit_breaker,
        )


@dataclass(frozen=True)
class ComplexityDecision:
    """Deterministic complexity classification for a single turn."""

    tier: TierName
    score: int
    reasons: tuple[str, ...]
    has_stack_trace_signal: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "score": self.score,
            "reasons": list(self.reasons),
        }


def strip_injected_routing_context(text: str) -> str:
    """Strip system-injected XML context blocks (e.g. ``<matched_playbooks>``) before complexity classification."""
    if not text:
        return ""
    stripped = _INJECTED_PAIRED_RE.sub(" ", text)
    stripped = _INJECTED_UNCLOSED_RE.sub(" ", stripped)
    return re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", stripped)).strip()


def _profile_tier_rank(
    profile_id: str | None,
    *,
    fast_profile_id: str | None,
    standard_profile_id: str | None,
    deep_profile_id: str | None,
) -> int | None:
    if not profile_id:
        return None
    if fast_profile_id is not None and profile_id == fast_profile_id:
        return 0
    if standard_profile_id is not None and profile_id == standard_profile_id:
        return 1
    if deep_profile_id is not None and profile_id == deep_profile_id:
        return 2
    return None


def is_reverse_upgrade(
    *,
    baseline_profile_id: str | None,
    target_profile_id: str | None,
    fast_profile_id: str | None,
    standard_profile_id: str | None,
    deep_profile_id: str | None,
) -> bool:
    """Return True when routing would upgrade a known lower-tier baseline to a higher-tier profile."""
    if not baseline_profile_id or not target_profile_id or baseline_profile_id == target_profile_id:
        return False
    base_rank = _profile_tier_rank(
        baseline_profile_id,
        fast_profile_id=fast_profile_id,
        standard_profile_id=standard_profile_id,
        deep_profile_id=deep_profile_id,
    )
    target_rank = _profile_tier_rank(
        target_profile_id,
        fast_profile_id=fast_profile_id,
        standard_profile_id=standard_profile_id,
        deep_profile_id=deep_profile_id,
    )
    return base_rank is not None and target_rank is not None and target_rank > base_rank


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

    cleaned = strip_injected_routing_context(text)
    deep_reasons: list[str] = []

    stack_trace_signal = bool(has_stack_trace or _has_stack_trace_text(cleaned))
    if stack_trace_signal:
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
        return ComplexityDecision(
            tier=RoutingTier.DEEP.value,
            score=score,
            reasons=tuple(deep_reasons),
            has_stack_trace_signal=stack_trace_signal,
        )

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
    selected_profile: str | None = None
    selected_reason = "fallback_unconfigured"
    if tier == RoutingTier.DEEP.value:
        if config.deep_profile_id is not None:
            selected_profile = config.deep_profile_id
            selected_reason = "tier_match:deep"
        elif config.standard_profile_id is not None:
            selected_profile = config.standard_profile_id
            selected_reason = "fallback_to_standard"
    elif tier == RoutingTier.FAST.value:
        if config.fast_profile_id is not None:
            selected_profile = config.fast_profile_id
            selected_reason = "tier_match:fast"
        elif config.standard_profile_id is not None:
            selected_profile = config.standard_profile_id
            selected_reason = "fallback_to_standard"
    elif tier == RoutingTier.STANDARD.value:
        if config.standard_profile_id is not None:
            selected_profile = config.standard_profile_id
            selected_reason = "tier_match:standard"

    if selected_profile is not None:
        if not config.allow_upgrade and is_reverse_upgrade(
            baseline_profile_id=fallback_profile_id,
            target_profile_id=selected_profile,
            fast_profile_id=config.fast_profile_id,
            standard_profile_id=config.standard_profile_id,
            deep_profile_id=config.deep_profile_id,
        ):
            return {
                "routed": False,
                "tier": tier,
                "profile_id": fallback_profile_id,
                "reason": "upgrade_disallowed",
            }
        return {
            "routed": True,
            "tier": tier,
            "profile_id": selected_profile,
            "reason": selected_reason,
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


async def _configured_profiles(*, pool: asyncpg.Pool | None = None) -> dict[str, Mapping[str, Any]]:
    rows = await db_profiles.list_profiles(pool=pool)
    return {str(row["id"]): row for row in rows if isinstance(row, Mapping) and row.get("id")}


def _row_has_binding_fields(row: Mapping[str, Any]) -> bool:
    return any(key in row for key in ("runtime", "runtime_type", "provider", "model", "runtime_id"))


async def _validate_profile_compatibility(
    profile_ids: Sequence[str],
    rows_by_id: Mapping[str, Mapping[str, Any]],
    *,
    pool: asyncpg.Pool | None = None,
) -> None:
    """Validate RFC 0001 capability and four-field pricing compatibility for full profile rows."""
    from .model_uses import REGISTRY, Incompatibility, _parse_profile, selection_incompatibilities

    worker_use = next((use for use in REGISTRY if use.id == "worker"), None)
    if worker_use is None:
        return

    full_rows = [(pid, rows_by_id[pid]) for pid in profile_ids if _row_has_binding_fields(rows_by_id[pid])]
    if not full_rows:
        return

    present = await db_profiles.api_keys_set(pool=pool)
    for pid, row in full_rows:
        parsed = _parse_profile(row)
        if parsed is None:
            raise IncompatibleProfileError(pid, [Incompatibility.BINDING_INVALID.value])
        reasons = selection_incompatibilities(worker_use, parsed, present=present)
        if reasons:
            raise IncompatibleProfileError(pid, [reason.value for reason in reasons])


async def get_config(*, pool: asyncpg.Pool | None = None) -> SmartRoutingConfig:
    """Read the persisted smart tiered routing configuration from ``system_settings``."""
    stored = await system_settings.get_settings([SETTING_KEY], pool=pool)
    return _decode_config(stored.get(SETTING_KEY))


async def update_config(
    *,
    enabled: Any = _UNSET,
    rollout_percent: Any = _UNSET,
    allow_upgrade: Any = _UNSET,
    fast_profile_id: Any = _UNSET,
    standard_profile_id: Any = _UNSET,
    deep_profile_id: Any = _UNSET,
    project_opt_in: Any = _UNSET,
    phase_policy: Any = _UNSET,
    circuit_breaker: Any = _UNSET,
    pool: asyncpg.Pool | None = None,
) -> SmartRoutingConfig:
    """Validate and persist updates to ``system_settings["routing.smart_tiers"]``.

    Every non-null tier profile ID (global or per-project opt-in) is verified
    against configured ``agent_profiles`` rows and RFC 0001 compatibility checks.
    """
    current = await get_config(pool=pool)
    merged: dict[str, Any] = current.to_dict()
    if enabled is not _UNSET:
        merged["enabled"] = enabled
    if rollout_percent is not _UNSET:
        merged["rollout_percent"] = rollout_percent
    if allow_upgrade is not _UNSET:
        merged["allow_upgrade"] = allow_upgrade
    if fast_profile_id is not _UNSET:
        merged["fast_profile_id"] = fast_profile_id
    if standard_profile_id is not _UNSET:
        merged["standard_profile_id"] = standard_profile_id
    if deep_profile_id is not _UNSET:
        merged["deep_profile_id"] = deep_profile_id
    if project_opt_in is not _UNSET:
        merged["project_opt_in"] = project_opt_in
    if phase_policy is not _UNSET:
        merged["phase_policy"] = phase_policy
    if circuit_breaker is not _UNSET:
        merged["circuit_breaker"] = circuit_breaker

    candidate = SmartRoutingConfig.from_mapping(merged)

    referenced = candidate.referenced_profile_ids()
    if referenced:
        rows_by_id = await _configured_profiles(pool=pool)
        missing = [pid for pid in referenced if pid not in rows_by_id]
        if missing:
            raise UnknownProfileError(missing)
        await _validate_profile_compatibility(referenced, rows_by_id, pool=pool)

    await system_settings.put_settings({SETTING_KEY: _encode_config(candidate)}, pool=pool)
    return candidate
