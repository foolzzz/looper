"""RFC 0001-compliant deterministic smart routing execution engine.

Applies the 6-stage routing pipeline:
1. Global switch & per-project opt-in gate (default off: zero drift).
2. Hard deep-tier phase lock (planner/reviewer/gate/advisor, locked phases,
   prior failures >= 1, or stack trace signals never downgrade to fast).
3. Circuit breaker check (open -> force strong profile; half_open -> 5% probe).
4. Sticky deterministic canary bucket (SHA-256 over ``project:task:use``).
5. Complexity classification & phase eligibility matching.
6. RFC 0001 profile compatibility & ``model_uses.cross_runtime_fallback`` guard
   with explicit ``fallback_policy.event()`` metadata.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import asyncpg

from ..db import profile_registry as db_profiles
from ..db import smart_routing_circuit as db_circuit
from . import fallback_policy, smart_routing, smart_routing_circuit

logger = logging.getLogger(__name__)

LOCKED_DEEP_USE_IDS: frozenset[str] = frozenset({"planner", "reviewer", "gate", "advisor"})


@dataclass(frozen=True)
class RoutingContext:
    """Inputs for a single deterministic routing decision."""

    use_id: str = "worker"
    text: str = ""
    project_id: str | None = None
    task_id: str | None = None
    phase: str | None = None
    has_stack_trace: bool = False
    file_count: int = 0
    prior_failures: int = 0
    is_readonly_query: bool = False
    fallback_profile_id: str | None = None


@dataclass(frozen=True)
class RoutingOutcome:
    """Typed result of the smart routing pipeline."""

    routed: bool
    tier: smart_routing.TierName
    profile_id: str | None
    baseline_profile_id: str | None
    reason: str
    bucket: int | None
    effective_rollout_percent: int
    circuit_state: str
    decision: smart_routing.ComplexityDecision
    fallback_event: dict[str, Any] | None = None

    def to_resolution_dict(self) -> dict[str, Any]:
        return {
            "routed": self.routed,
            "tier": self.tier,
            "profile_id": self.profile_id,
            "reason": self.reason,
            "bucket": self.bucket,
            "effective_rollout_percent": self.effective_rollout_percent,
            "circuit_state": self.circuit_state,
            "fallback_event": self.fallback_event,
        }


def compute_canary_bucket(project_id: str | None, task_id: str | None, use_id: str) -> int:
    """Compute sticky deterministic canary bucket in ``[0, 99]``."""
    scope_project = (project_id or "").strip() or db_circuit.GLOBAL_PROJECT_ID
    scope_task = (task_id or "").strip()
    digest = hashlib.sha256(f"{scope_project}:{scope_task}:{use_id}".encode()).hexdigest()
    return int(digest[:8], 16) % 100


def _effective_scope(
    config: smart_routing.SmartRoutingConfig,
    project_id: str | None,
) -> tuple[bool, int, str | None, str | None]:
    """Resolve ``(enabled, rollout_percent, fast_profile_id, deep_profile_id)`` for ``project_id``."""
    if project_id and project_id in config.project_opt_in:
        opt = config.project_opt_in[project_id]
        return (
            opt.enabled,
            opt.rollout_percent,
            opt.fast_profile_id if opt.fast_profile_id is not None else config.fast_profile_id,
            opt.deep_profile_id if opt.deep_profile_id is not None else config.deep_profile_id,
        )
    return (
        config.enabled,
        config.rollout_percent,
        config.fast_profile_id,
        config.deep_profile_id,
    )


def evaluate_routing_sync(
    config: smart_routing.SmartRoutingConfig,
    ctx: RoutingContext,
    *,
    active_circuit: Mapping[str, Any] | None = None,
) -> RoutingOutcome:
    """Pure synchronous 5-stage deterministic routing decision (stages 1–5; stage 6 checks DB/runtime)."""
    decision = smart_routing.classify_turn_complexity(
        ctx.text,
        has_stack_trace=ctx.has_stack_trace,
        file_count=ctx.file_count,
        prior_failures=ctx.prior_failures,
        is_readonly_query=ctx.is_readonly_query,
    )
    circuit_status = smart_routing_circuit.circuit_runtime_status(active_circuit)
    circuit_state = str(circuit_status["state"])

    # Stage 1: Global switch & project opt-in gate.
    effective_enabled, effective_rollout, effective_fast, effective_deep = _effective_scope(
        config, ctx.project_id
    )
    if not effective_enabled or effective_rollout <= 0:
        return RoutingOutcome(
            routed=False,
            tier=decision.tier,
            profile_id=ctx.fallback_profile_id,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="disabled",
            bucket=None,
            effective_rollout_percent=0 if not effective_enabled else effective_rollout,
            circuit_state=circuit_state,
            decision=decision,
        )

    # Stage 2: Hard deep-tier phase lock (never downgrade critical roles/phases/retries/crashes).
    phase = (ctx.phase or "").strip() or None
    is_locked_deep = (
        ctx.use_id in LOCKED_DEEP_USE_IDS
        or (phase is not None and phase in config.phase_policy.lock_deep_phases)
        or ctx.prior_failures >= 1
        or ctx.has_stack_trace
    )
    if is_locked_deep:
        target = effective_deep if effective_deep is not None else ctx.fallback_profile_id
        routed = effective_deep is not None and effective_deep != ctx.fallback_profile_id
        return RoutingOutcome(
            routed=routed,
            tier=smart_routing.RoutingTier.DEEP.value,
            profile_id=target,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="phase_locked_deep",
            bucket=None,
            effective_rollout_percent=effective_rollout,
            circuit_state=circuit_state,
            decision=decision,
        )

    # Stage 3: Circuit breaker enforcement.
    if circuit_status["blocking"]:
        target = effective_deep if effective_deep is not None else ctx.fallback_profile_id
        return RoutingOutcome(
            routed=False,
            tier=smart_routing.RoutingTier.DEEP.value,
            profile_id=target,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="circuit_breaker_open",
            bucket=None,
            effective_rollout_percent=0,
            circuit_state=circuit_state,
            decision=decision,
        )

    probe_rollout = effective_rollout
    if circuit_status["probe_percent"] is not None:
        probe_rollout = min(effective_rollout, int(circuit_status["probe_percent"]))

    # Stage 4: Sticky canary bucket.
    bucket = compute_canary_bucket(ctx.project_id, ctx.task_id, ctx.use_id)
    if bucket >= probe_rollout:
        return RoutingOutcome(
            routed=False,
            tier=decision.tier,
            profile_id=ctx.fallback_profile_id,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="canary_holdout",
            bucket=bucket,
            effective_rollout_percent=probe_rollout,
            circuit_state=circuit_state,
            decision=decision,
        )

    # Stage 5: Complexity & phase eligibility matching.
    tier = decision.tier
    if tier == smart_routing.RoutingTier.FAST.value:
        if phase is not None and phase not in config.phase_policy.allow_fast_phases:
            if config.standard_profile_id is not None:
                return RoutingOutcome(
                    routed=config.standard_profile_id != ctx.fallback_profile_id,
                    tier=smart_routing.RoutingTier.STANDARD.value,
                    profile_id=config.standard_profile_id,
                    baseline_profile_id=ctx.fallback_profile_id,
                    reason="phase_not_fast_eligible",
                    bucket=bucket,
                    effective_rollout_percent=probe_rollout,
                    circuit_state=circuit_state,
                    decision=decision,
                )
            return RoutingOutcome(
                routed=False,
                tier=smart_routing.RoutingTier.STANDARD.value,
                profile_id=ctx.fallback_profile_id,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="phase_not_fast_eligible",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )
        if effective_fast is not None:
            return RoutingOutcome(
                routed=effective_fast != ctx.fallback_profile_id,
                tier=tier,
                profile_id=effective_fast,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="tier_match:fast",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )
        if config.standard_profile_id is not None:
            return RoutingOutcome(
                routed=config.standard_profile_id != ctx.fallback_profile_id,
                tier=tier,
                profile_id=config.standard_profile_id,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="fallback_to_standard",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )
    elif tier == smart_routing.RoutingTier.DEEP.value:
        if effective_deep is not None:
            return RoutingOutcome(
                routed=effective_deep != ctx.fallback_profile_id,
                tier=tier,
                profile_id=effective_deep,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="tier_match:deep",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )
        if config.standard_profile_id is not None:
            return RoutingOutcome(
                routed=config.standard_profile_id != ctx.fallback_profile_id,
                tier=tier,
                profile_id=config.standard_profile_id,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="fallback_to_standard",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )
    elif tier == smart_routing.RoutingTier.STANDARD.value:
        if config.standard_profile_id is not None:
            return RoutingOutcome(
                routed=config.standard_profile_id != ctx.fallback_profile_id,
                tier=tier,
                profile_id=config.standard_profile_id,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="tier_match:standard",
                bucket=bucket,
                effective_rollout_percent=probe_rollout,
                circuit_state=circuit_state,
                decision=decision,
            )

    return RoutingOutcome(
        routed=False,
        tier=tier,
        profile_id=ctx.fallback_profile_id,
        baseline_profile_id=ctx.fallback_profile_id,
        reason="fallback_unconfigured",
        bucket=bucket,
        effective_rollout_percent=probe_rollout,
        circuit_state=circuit_state,
        decision=decision,
    )


async def resolve_smart_route(
    ctx: RoutingContext,
    *,
    config: smart_routing.SmartRoutingConfig | None = None,
    baseline_profile: Any | None = None,
    pool: asyncpg.Pool | None = None,
) -> RoutingOutcome:
    """Execute the full 6-stage RFC 0001 routing pipeline including DB circuit & boundary guards."""
    cfg = config if config is not None else await smart_routing.get_config(pool=pool)

    # Fast short-circuit when globally disabled and project has no opt-in: zero DB overhead.
    effective_enabled, effective_rollout, _, _ = _effective_scope(cfg, ctx.project_id)
    if not effective_enabled or effective_rollout <= 0:
        return evaluate_routing_sync(cfg, ctx, active_circuit=None)

    active_circuit = await db_circuit.get_active_circuit(ctx.project_id, ctx.use_id, pool=pool)
    outcome = evaluate_routing_sync(cfg, ctx, active_circuit=active_circuit)

    if not outcome.routed or outcome.profile_id is None or outcome.profile_id == ctx.fallback_profile_id:
        return outcome

    # Stage 6: Compatibility & cross-runtime boundary guard (RFC 0001).
    from .model_uses import REGISTRY, _parse_profile, selection_incompatibilities

    target_row = await db_profiles.get_profile(outcome.profile_id, pool=pool)
    if target_row is None:
        return RoutingOutcome(
            routed=False,
            tier=outcome.tier,
            profile_id=ctx.fallback_profile_id,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="target_profile_missing",
            bucket=outcome.bucket,
            effective_rollout_percent=outcome.effective_rollout_percent,
            circuit_state=outcome.circuit_state,
            decision=outcome.decision,
        )

    target_profile = _parse_profile(target_row)
    if target_profile is None:
        return RoutingOutcome(
            routed=False,
            tier=outcome.tier,
            profile_id=ctx.fallback_profile_id,
            baseline_profile_id=ctx.fallback_profile_id,
            reason="target_profile_incompatible",
            bucket=outcome.bucket,
            effective_rollout_percent=outcome.effective_rollout_percent,
            circuit_state=outcome.circuit_state,
            decision=outcome.decision,
        )

    use_entry = next((u for u in REGISTRY if u.id == ctx.use_id), None)
    if use_entry is not None:
        present = await db_profiles.api_keys_set(pool=pool)
        incompat = selection_incompatibilities(use_entry, target_profile, present=present)
        if incompat:
            return RoutingOutcome(
                routed=False,
                tier=outcome.tier,
                profile_id=ctx.fallback_profile_id,
                baseline_profile_id=ctx.fallback_profile_id,
                reason="target_profile_incompatible",
                bucket=outcome.bucket,
                effective_rollout_percent=outcome.effective_rollout_percent,
                circuit_state=outcome.circuit_state,
                decision=outcome.decision,
            )

    source_profile = baseline_profile
    if source_profile is None and ctx.fallback_profile_id:
        src_row = await db_profiles.get_profile(ctx.fallback_profile_id, pool=pool)
        if src_row is not None:
            source_profile = _parse_profile(src_row)

    fb_event: dict[str, Any] | None = None
    if source_profile is not None:
        if fallback_policy.crosses(source_profile, target_profile):
            mode = await fallback_policy.load(pool=pool)
            if mode is fallback_policy.Mode.REFUSE:
                refused_event = {
                    **fallback_policy.event(ctx.use_id, source_profile, target_profile, "cross_runtime_refused"),
                    "event": fallback_policy.REFUSED_EVENT_KIND,
                    "code": fallback_policy.REFUSED,
                }
                return RoutingOutcome(
                    routed=False,
                    tier=outcome.tier,
                    profile_id=ctx.fallback_profile_id,
                    baseline_profile_id=ctx.fallback_profile_id,
                    reason="cross_runtime_refused",
                    bucket=outcome.bucket,
                    effective_rollout_percent=outcome.effective_rollout_percent,
                    circuit_state=outcome.circuit_state,
                    decision=outcome.decision,
                    fallback_event=refused_event,
                )
        fb_event = fallback_policy.event(
            ctx.use_id,
            source_profile,
            target_profile,
            f"smart_routing:{outcome.reason}",
        )

    return RoutingOutcome(
        routed=True,
        tier=outcome.tier,
        profile_id=outcome.profile_id,
        baseline_profile_id=ctx.fallback_profile_id,
        reason=outcome.reason,
        bucket=outcome.bucket,
        effective_rollout_percent=outcome.effective_rollout_percent,
        circuit_state=outcome.circuit_state,
        decision=outcome.decision,
        fallback_event=fb_event,
    )
