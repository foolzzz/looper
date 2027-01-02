"""Anti-cost-inversion circuit breaker for smart tiered routing (RFC 0001).

Evaluates real retry-rate, first-pass-rate, and per-task total cost signals
comparing ``routed_fast`` steps against ``baseline`` strong-model steps:

- Never treats ``cost_status != "known"`` or ``NULL`` cost as ``$0``.
- Trips automatically when retry rate rises beyond ``max_retry_rate_delta``,
  first-pass rate drops beyond ``max_first_pass_drop``, or total task cost
  inverts above ``baseline_mean_cost_usd * max_cost_inversion_ratio``.
- Records ``routing_circuit_breaks`` with Top-3 rework task IDs as pending
  eval negative-sample leads, and emits typed ``fallback_policy.event()``
  metadata when switching traffic back to the strong profile.
- Never silently resumes full rollout after cooldown expires: operators must
  explicitly reset to ``half_open`` (5% probe) or ``closed``.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

import asyncpg

from ..db import profile_registry as db_profiles
from ..db import smart_routing_circuit as db_circuit
from . import fallback_policy, smart_routing

logger = logging.getLogger(__name__)

CostStatusLiteral = Literal["known", "estimated", "subscription_unpriced", "unknown"]
CircuitStateLiteral = Literal["open", "half_open", "closed"]
ResetTargetLiteral = Literal["closed", "half_open"]

HALF_OPEN_PROBE_PERCENT = 5
VALID_CIRCUIT_STATES: tuple[str, ...] = ("open", "half_open", "closed")
VALID_RESET_STATES: tuple[str, ...] = ("closed", "half_open")
VALID_TRIGGER_REASONS: tuple[str, ...] = (
    "retry_rate_regression",
    "first_pass_drop",
    "cost_inversion",
    "manual_trip",
)


class CircuitBreakerError(smart_routing.SmartRoutingError):
    """Domain error raised on invalid circuit breaker operations."""


class CircuitNotFoundError(CircuitBreakerError):
    """Raised when resetting a ``break_id`` that does not exist."""


@dataclass(frozen=True)
class GroupMetrics:
    """Aggregated step-quality and task-cost metrics for one routing cohort."""

    sample_size: int
    retry_rate: float
    first_pass_rate: float
    mean_cost_usd: float | None = None
    cost_status: CostStatusLiteral = "unknown"
    top_rework_task_ids: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> GroupMetrics:
        sample_size = int(raw.get("sample_size", 0))
        retry_rate = float(raw.get("retry_rate", 0.0))
        first_pass_rate = float(raw.get("first_pass_rate", 1.0))
        mean_cost = raw.get("mean_cost_usd")
        mean_cost_usd = float(mean_cost) if mean_cost is not None else None
        cost_status = str(raw.get("cost_status", "unknown"))
        if cost_status not in ("known", "estimated", "subscription_unpriced", "unknown"):
            cost_status = "unknown"
        tasks = raw.get("top_rework_task_ids") or ()
        return cls(
            sample_size=sample_size,
            retry_rate=retry_rate,
            first_pass_rate=first_pass_rate,
            mean_cost_usd=mean_cost_usd,
            cost_status=cost_status,  # type: ignore[arg-type]
            top_rework_task_ids=tuple(str(t) for t in tasks if t)[:3],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_size": self.sample_size,
            "retry_rate": self.retry_rate,
            "first_pass_rate": self.first_pass_rate,
            "mean_cost_usd": self.mean_cost_usd,
            "cost_status": self.cost_status,
            "top_rework_task_ids": list(self.top_rework_task_ids),
        }


@dataclass(frozen=True)
class CircuitEvaluation:
    """Pure deterministic evaluation verdict for one ``(project_id, use_id)`` window."""

    should_trip: bool
    trigger_reason: str | None
    detail: str
    retry_rate_delta: float | None
    first_pass_drop: float | None
    cost_ratio: float | None
    sample_task_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "should_trip": self.should_trip,
            "trigger_reason": self.trigger_reason,
            "detail": self.detail,
            "retry_rate_delta": self.retry_rate_delta,
            "first_pass_drop": self.first_pass_drop,
            "cost_ratio": self.cost_ratio,
            "sample_task_ids": list(self.sample_task_ids),
        }


def evaluate_circuit_signals(
    routed: GroupMetrics,
    baseline: GroupMetrics,
    policy: smart_routing.CircuitBreakerConfig,
) -> CircuitEvaluation:
    """Deterministically evaluate whether fast-tier routing should trip the circuit breaker.

    Checks:
    1. Minimum sample gate on both cohorts (``routed.sample_size >= min_samples``
       and ``baseline.sample_size >= min_samples``).
    2. Anti-cost-inversion gate (only when both cohorts have ``cost_status == 'known'``
       and ``baseline.mean_cost_usd > 0``): ``routed / baseline > max_cost_inversion_ratio``.
    3. Quality degradation gates:
       - ``routed.retry_rate - baseline.retry_rate > max_retry_rate_delta``
       - ``baseline.first_pass_rate - routed.first_pass_rate > max_first_pass_drop``
    """
    if not policy.enabled:
        return CircuitEvaluation(
            should_trip=False,
            trigger_reason=None,
            detail="circuit_breaker_disabled",
            retry_rate_delta=None,
            first_pass_drop=None,
            cost_ratio=None,
            sample_task_ids=(),
        )

    if routed.sample_size < policy.min_samples or baseline.sample_size < policy.min_samples:
        return CircuitEvaluation(
            should_trip=False,
            trigger_reason=None,
            detail=(
                f"insufficient_samples: routed={routed.sample_size}, "
                f"baseline={baseline.sample_size}, min_samples={policy.min_samples}"
            ),
            retry_rate_delta=None,
            first_pass_drop=None,
            cost_ratio=None,
            sample_task_ids=(),
        )

    retry_delta = round(routed.retry_rate - baseline.retry_rate, 6)
    first_pass_drop = round(baseline.first_pass_rate - routed.first_pass_rate, 6)
    cost_ratio: float | None = None

    if (
        routed.cost_status == "known"
        and baseline.cost_status == "known"
        and routed.mean_cost_usd is not None
        and baseline.mean_cost_usd is not None
        and baseline.mean_cost_usd > 0.0
    ):
        cost_ratio = round(routed.mean_cost_usd / baseline.mean_cost_usd, 6)

    leads = tuple(routed.top_rework_task_ids[:3])

    if cost_ratio is not None and cost_ratio > policy.max_cost_inversion_ratio:
        return CircuitEvaluation(
            should_trip=True,
            trigger_reason="cost_inversion",
            detail=(
                f"cost_inversion: routed_mean_cost_usd={routed.mean_cost_usd:.4f} vs "
                f"baseline={baseline.mean_cost_usd:.4f} (ratio={cost_ratio:.3f} > "
                f"{policy.max_cost_inversion_ratio:.3f})"
            ),
            retry_rate_delta=retry_delta,
            first_pass_drop=first_pass_drop,
            cost_ratio=cost_ratio,
            sample_task_ids=leads,
        )

    if retry_delta > policy.max_retry_rate_delta:
        return CircuitEvaluation(
            should_trip=True,
            trigger_reason="retry_rate_regression",
            detail=(
                f"retry_rate_regression: routed={routed.retry_rate:.3f} vs "
                f"baseline={baseline.retry_rate:.3f} (delta=+{retry_delta:.3f} > "
                f"+{policy.max_retry_rate_delta:.3f})"
            ),
            retry_rate_delta=retry_delta,
            first_pass_drop=first_pass_drop,
            cost_ratio=cost_ratio,
            sample_task_ids=leads,
        )

    if first_pass_drop > policy.max_first_pass_drop:
        return CircuitEvaluation(
            should_trip=True,
            trigger_reason="first_pass_drop",
            detail=(
                f"first_pass_drop: routed={routed.first_pass_rate:.3f} vs "
                f"baseline={baseline.first_pass_rate:.3f} (drop={first_pass_drop:.3f} > "
                f"{policy.max_first_pass_drop:.3f})"
            ),
            retry_rate_delta=retry_delta,
            first_pass_drop=first_pass_drop,
            cost_ratio=cost_ratio,
            sample_task_ids=leads,
        )

    return CircuitEvaluation(
        should_trip=False,
        trigger_reason=None,
        detail="healthy",
        retry_rate_delta=retry_delta,
        first_pass_drop=first_pass_drop,
        cost_ratio=cost_ratio,
        sample_task_ids=(),
    )


def circuit_runtime_status(
    record: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute effective runtime enforcement status for a circuit record.

    An ``open`` circuit ALWAYS stays blocking even after ``cooldown_until`` passes;
    operators must explicitly reset it to ``half_open`` (5% probe) or ``closed``.
    """
    if record is None:
        return {
            "state": "closed",
            "blocking": False,
            "probe_percent": None,
            "cooldown_elapsed": False,
            "fallback_profile_id": None,
        }
    state = str(record.get("state") or "closed")
    raw_fallback = record.get("fallback_profile_id")
    fallback_profile_id = (
        raw_fallback.strip()
        if isinstance(raw_fallback, str) and raw_fallback.strip() and raw_fallback.strip() != "baseline"
        else None
    )
    cooldown_raw = record.get("cooldown_until")
    now_dt = now or datetime.now(timezone.utc)
    cooldown_elapsed = False
    if cooldown_raw:
        try:
            cooldown_dt = (
                cooldown_raw
                if isinstance(cooldown_raw, datetime)
                else datetime.fromisoformat(str(cooldown_raw))
            )
            if cooldown_dt.tzinfo is None:
                cooldown_dt = cooldown_dt.replace(tzinfo=timezone.utc)
            cooldown_elapsed = now_dt >= cooldown_dt
        except ValueError:
            cooldown_elapsed = False

    if state == "open":
        return {
            "state": "open",
            "blocking": True,
            "probe_percent": 0,
            "cooldown_elapsed": cooldown_elapsed,
            "fallback_profile_id": fallback_profile_id,
        }
    if state == "half_open":
        return {
            "state": "half_open",
            "blocking": False,
            "probe_percent": HALF_OPEN_PROBE_PERCENT,
            "cooldown_elapsed": cooldown_elapsed,
            "fallback_profile_id": fallback_profile_id,
        }
    return {
        "state": "closed",
        "blocking": False,
        "probe_percent": None,
        "cooldown_elapsed": cooldown_elapsed,
        "fallback_profile_id": fallback_profile_id,
    }


async def _build_fallback_event(
    use_id: str,
    from_profile_id: str,
    fallback_profile_id: str,
    reason: str,
    *,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any] | None:
    """Build a typed ``fallback_policy.event()`` record when both profiles resolve."""
    from .model_uses import _parse_profile

    try:
        src_row = await db_profiles.get_profile(from_profile_id, pool=pool)
        dst_row = await db_profiles.get_profile(fallback_profile_id, pool=pool)
    except Exception:
        return None
    src = _parse_profile(src_row) if src_row is not None else None
    dst = _parse_profile(dst_row) if dst_row is not None else None
    if src is None or dst is None:
        return None
    return fallback_policy.event(use_id, src, dst, reason)


async def list_circuits(
    *,
    project_id: str | None = None,
    use_id: str | None = None,
    state: str | None = None,
    limit: int = 50,
    pool: asyncpg.Pool | None = None,
) -> list[dict[str, Any]]:
    if state is not None and state not in VALID_CIRCUIT_STATES:
        raise CircuitBreakerError(f"state must be one of {', '.join(VALID_CIRCUIT_STATES)}")
    rows = await db_circuit.list_circuits(
        project_id=project_id,
        use_id=use_id,
        state=state,
        limit=limit,
        pool=pool,
    )
    now = datetime.now(timezone.utc)
    enriched: list[dict[str, Any]] = []
    for row in rows:
        status = circuit_runtime_status(row, now=now)
        enriched.append({**row, "cooldown_elapsed": status["cooldown_elapsed"]})
    return enriched


async def reset_circuit(
    break_id: str,
    *,
    target_state: str = "closed",
    reset_by: str = "operator",
    reset_reason: str = "",
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    if not isinstance(break_id, str) or not break_id.strip():
        raise CircuitBreakerError("break_id must be a non-empty string")
    if target_state not in VALID_RESET_STATES:
        raise CircuitBreakerError(f"target_state must be one of {', '.join(VALID_RESET_STATES)}")
    updated = await db_circuit.reset_circuit(
        break_id.strip(),
        target_state=target_state,
        reset_by=(reset_by or "operator").strip()[:128],
        reset_reason=(reset_reason or "").strip()[:500],
        pool=pool,
    )
    if updated is None:
        raise CircuitNotFoundError(f"circuit break not found: {break_id}")
    status = circuit_runtime_status(updated)
    return {**updated, "cooldown_elapsed": status["cooldown_elapsed"]}


async def evaluate_and_trip(
    *,
    project_id: str | None = None,
    use_id: str = "worker",
    dry_run: bool = False,
    routed_signals: Mapping[str, Any] | None = None,
    baseline_signals: Mapping[str, Any] | None = None,
    pool: asyncpg.Pool | None = None,
) -> dict[str, Any]:
    """Evaluate circuit breaker window signals and trip ``routing_circuit_breaks`` when regressed."""
    config = await smart_routing.get_config(pool=pool)
    policy = config.circuit_breaker

    scope_project = db_circuit.normalize_project_scope(project_id)
    opt = config.project_opt_in.get(project_id or "") if project_id else None
    fast_profile_id = (opt.fast_profile_id if opt and opt.fast_profile_id else config.fast_profile_id)
    fallback_profile_id = (
        (opt.deep_profile_id if opt and opt.deep_profile_id else config.deep_profile_id)
        or config.standard_profile_id
        or fast_profile_id
        or "baseline"
    )

    if routed_signals is not None and baseline_signals is not None:
        routed = GroupMetrics.from_mapping(routed_signals)
        baseline = GroupMetrics.from_mapping(baseline_signals)
    else:
        if not fast_profile_id:
            return {
                "project_id": scope_project,
                "use_id": use_id,
                "dry_run": dry_run,
                "evaluation": CircuitEvaluation(
                    should_trip=False,
                    trigger_reason=None,
                    detail="fast_profile_unconfigured",
                    retry_rate_delta=None,
                    first_pass_drop=None,
                    cost_ratio=None,
                    sample_task_ids=(),
                ).to_dict(),
                "routed": GroupMetrics(0, 0.0, 1.0).to_dict(),
                "baseline": GroupMetrics(0, 0.0, 1.0).to_dict(),
                "circuit": None,
                "fallback_event": None,
            }
        queried = await db_circuit.query_window_signals(
            project_id,
            fast_profile_id=fast_profile_id,
            use_id=use_id,
            window_days=policy.window_days,
            pool=pool,
        )
        routed = GroupMetrics.from_mapping(queried["routed"])
        baseline = GroupMetrics.from_mapping(queried["baseline"])

    evaluation = evaluate_circuit_signals(routed, baseline, policy)
    circuit_record: dict[str, Any] | None = None
    fb_event: dict[str, Any] | None = None

    if evaluation.should_trip and not dry_run:
        from_pid = fast_profile_id or "fast_unconfigured"
        circuit_record = await db_circuit.open_circuit(
            project_id=project_id,
            use_id=use_id,
            from_profile_id=from_pid,
            fallback_profile_id=fallback_profile_id,
            trigger_reason=evaluation.trigger_reason or "retry_rate_regression",
            window_days=policy.window_days,
            sample_size=routed.sample_size + baseline.sample_size,
            routed_retry_rate=routed.retry_rate,
            baseline_retry_rate=baseline.retry_rate,
            routed_mean_cost_usd=routed.mean_cost_usd,
            baseline_mean_cost_usd=baseline.mean_cost_usd,
            sample_task_ids=evaluation.sample_task_ids,
            cooldown_hours=policy.cooldown_hours,
            pool=pool,
        )
        status = circuit_runtime_status(circuit_record)
        circuit_record = {**circuit_record, "cooldown_elapsed": status["cooldown_elapsed"]}
        fb_event = await _build_fallback_event(
            use_id,
            from_pid,
            fallback_profile_id,
            f"smart_routing_circuit_trip:{evaluation.trigger_reason}",
            pool=pool,
        )
        logger.warning(
            "smart_routing circuit breaker tripped for project=%s use=%s reason=%s leads=%s",
            scope_project,
            use_id,
            evaluation.trigger_reason,
            list(evaluation.sample_task_ids),
        )

    return {
        "project_id": scope_project,
        "use_id": use_id,
        "dry_run": dry_run,
        "evaluation": evaluation.to_dict(),
        "routed": routed.to_dict(),
        "baseline": baseline.to_dict(),
        "circuit": circuit_record,
        "fallback_event": fb_event,
    }
