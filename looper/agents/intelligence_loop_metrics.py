"""Pure aggregation engine for M3 Track A intelligence-loop observability and ``unpriced_runs`` diagnosis.

Zero LLM calls. Reuses ``looper.agents.metrics`` task-quality figures and Wilson 95% intervals,
classifies every ended ``cost_usd IS NULL`` run into one of four deterministic mutually-exclusive
root causes, and aggregates 4-tier Bot memory hit rate, 6 deterministic guardrails (including
operator false-positive overrides), and 3am Tidy-up undo rate.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..db import collaboration_metrics as db_collab_metrics
from ..db import intelligence_loop as db_il
from . import eval_flywheel, metrics
from .bot_memory import PROMPT_MAX_CHARS
from .log_redaction import redact, redact_diagnostic, strip_ansi
from .run_usage import CostStatus
from .runtimes.pricing import BUILTIN_PRICES, CLAUDE_CODE_ALIASES, DEEPSEEK_MODEL_ALIASES, _deepseek_alias, base_model

UNPRICED_CAUSES: tuple[str, ...] = (
    "missing_catalog_price",
    "subscription_oauth",
    "aborted_no_result",
    "model_alias_mismatch",
)

_ABORTED_STATUSES = frozenset({"failed", "cancelled", "interrupted", "timeout"})
_OAUTH_VENDOR_TYPES = frozenset({
    "claude-subscription",
    "codex-login",
    "grok-login",
    "cursor-login",
    "coco-login",
    "acp-command",
})

_GUARDRAIL_KEYS: tuple[str, ...] = (
    "secret_detected",
    "provenance_stamped",
    "protected_line_restored",
    "bulk_delete_restored",
    "path_stale_flagged",
    "resurrection_blocked",
    "concurrent_conflict",
    "burst_barrier_blocked",
)

_GUARDRAIL_ALIASES: Mapping[str, str] = {
    "secret_detected": "secret_detected",
    "secret_rejected": "secret_detected",
    "provenance_stamped": "provenance_stamped",
    "protected_line_restored": "protected_line_restored",
    "bulk_delete_restored": "bulk_delete_restored",
    "accidental_deletion_restored": "bulk_delete_restored",
    "path_stale_flagged": "path_stale_flagged",
    "nonexistent_path_flagged": "path_stale_flagged",
    "resurrection_blocked": "resurrection_blocked",
    "tombstone_resurrection_blocked": "resurrection_blocked",
    "concurrent_conflict": "concurrent_conflict",
    "version_conflict": "concurrent_conflict",
    "sha_mismatch": "concurrent_conflict",
    "burst_barrier_blocked": "burst_barrier_blocked",
    "sibling_burst_barrier": "burst_barrier_blocked",
}

_TIDY_ACTION_KEYS: tuple[str, ...] = (
    "merge",
    "retire",
    "demote",
    "journal_migrate",
    "operator_chat_add",
)

_REMEDIATION_META: Mapping[str, dict[str, str]] = {
    "missing_catalog_price": {
        "remediation": (
            "Add all four per-million-token prices (input, output, cache read, cache write) "
            "for this model in Settings -> Providers so spend caps and cost metrics stay known."
        ),
        "target_hash": "#settings/providers",
    },
    "subscription_oauth": {
        "remediation": (
            "OAuth subscription runs are governed by usage windows rather than USD bills; "
            "confirm 0.0 or equivalent pricing in Settings -> Providers to avoid unknown-cost noise."
        ),
        "target_hash": "#settings/providers",
    },
    "aborted_no_result": {
        "remediation": (
            "The run ended before emitting a terminal result event (crash, timeout, or kill). "
            "Inspect the linked record/task logs for startup timeouts or host interruptions."
        ),
        "target_hash": "#history",
    },
    "model_alias_mismatch": {
        "remediation": (
            "The runtime reported a prefixed or dated model alias that did not match the catalog key. "
            "Add an alias or canonical model entry in Settings -> Providers."
        ),
        "target_hash": "#settings/providers",
    },
}


def canonical_guardrail_code(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = str(raw).strip().lower()
    return _GUARDRAIL_ALIASES.get(cleaned, cleaned if cleaned in _GUARDRAIL_KEYS else None)


def _safe_error_summary(raw: Any, *, max_chars: int = 160) -> str:
    if not raw:
        return ""
    text = redact_diagnostic(redact(strip_ansi(str(raw))))
    return " ".join(text.split())[:max_chars]


def _total_tokens(row: Mapping[str, Any]) -> int:
    total = 0
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
        val = row.get(key)
        if isinstance(val, int) and val > 0:
            total += val
    return total


def _has_no_reported_tokens(row: Mapping[str, Any]) -> bool:
    return all(
        row.get(key) is None
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
    )


def _strip_gateway_prefix(model_name: str) -> str:
    if "/" in model_name:
        return model_name.rsplit("/", 1)[-1].strip()
    return model_name.strip()


def _index_catalog(catalog: Mapping[str, Any]) -> dict[str, Any]:
    providers_by_id: dict[str, dict[str, Any]] = {
        str(p["id"]): dict(p) for p in catalog.get("providers") or ()
    }
    models_by_id: dict[str, dict[str, Any]] = {}
    exact_models: dict[str, list[dict[str, Any]]] = defaultdict(list)
    normalized_models: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in catalog.get("models") or ():
        md = dict(m)
        models_by_id[str(md["id"])] = md
        name = str(md.get("name") or "")
        if name:
            exact_models[name].append(md)
            normalized_models[base_model(name)].append(md)
    profiles_by_id: dict[str, dict[str, Any]] = {
        str(p["id"]): dict(p) for p in catalog.get("profiles") or ()
    }
    aliases_by_name: dict[str, dict[str, Any]] = {}
    for a in catalog.get("aliases") or ():
        alias = str(a.get("alias") or "")
        mid = str(a.get("model_id") or "")
        if alias and mid in models_by_id:
            aliases_by_name[alias] = models_by_id[mid]
    return {
        "providers_by_id": providers_by_id,
        "models_by_id": models_by_id,
        "exact_models": exact_models,
        "normalized_models": normalized_models,
        "profiles_by_id": profiles_by_id,
        "aliases_by_name": aliases_by_name,
    }


def _resolve_provider_for_row(
    row: Mapping[str, Any],
    idx: Mapping[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    providers_by_id = idx["providers_by_id"]
    profiles_by_id = idx["profiles_by_id"]
    models_by_id = idx["models_by_id"]

    # 1. Explicit provider_id in metadata or nested profile/model_choice.
    for candidate in (
        meta.get("provider_id"),
        (meta.get("profile") or {}).get("provider_id") if isinstance(meta.get("profile"), Mapping) else None,
        (meta.get("model_choice") or {}).get("provider_id") if isinstance(meta.get("model_choice"), Mapping) else None,
    ):
        if isinstance(candidate, str) and candidate in providers_by_id:
            return candidate, providers_by_id[candidate]

    # 2. Via profile_id -> agent_profiles.model_id -> llm_models.provider_id.
    for profile_key in (
        meta.get("profile_id"),
        (meta.get("profile") or {}).get("id") if isinstance(meta.get("profile"), Mapping) else None,
    ):
        if isinstance(profile_key, str) and profile_key in profiles_by_id:
            model_id = str(profiles_by_id[profile_key].get("model_id") or "")
            model_row = models_by_id.get(model_id)
            if model_row:
                pid = str(model_row.get("provider_id") or "")
                return pid or None, providers_by_id.get(pid)

    # 3. Via model name exact match when unambiguous.
    reported = str(row.get("model") or "").strip()
    if reported and reported in idx["exact_models"]:
        matched = idx["exact_models"][reported]
        pid = str(matched[0].get("provider_id") or "")
        return pid or None, providers_by_id.get(pid)

    return None, None


def _suggest_canonical_model(
    reported: str,
    idx: Mapping[str, Any],
) -> tuple[bool, str | None]:
    """Return ``(is_alias_mismatch, suggested_canonical_name)`` for a reported runtime model name."""
    if not reported:
        return False, None
    exact_models = idx["exact_models"]
    normalized_models = idx["normalized_models"]
    aliases_by_name = idx["aliases_by_name"]

    if reported in exact_models or reported in aliases_by_name:
        return False, None

    stripped = _strip_gateway_prefix(reported)
    norm_reported = base_model(reported)
    norm_stripped = base_model(stripped)

    # Check if stripping gateway prefix or date/context suffix lands on a known catalog or built-in model.
    has_prefix_or_suffix = (stripped != reported) or (norm_stripped != reported.lower())
    for candidate in (stripped, norm_reported, norm_stripped):
        if candidate in exact_models:
            return True, str(exact_models[candidate][0]["name"])
        if candidate in aliases_by_name:
            return True, str(aliases_by_name[candidate]["name"])
        if candidate in normalized_models:
            return True, str(normalized_models[candidate][0]["name"])
        if candidate in BUILTIN_PRICES and has_prefix_or_suffix:
            return True, candidate
        if candidate in CLAUDE_CODE_ALIASES and has_prefix_or_suffix:
            return True, CLAUDE_CODE_ALIASES[candidate]
        if candidate in DEEPSEEK_MODEL_ALIASES and has_prefix_or_suffix:
            return True, DEEPSEEK_MODEL_ALIASES[candidate]
        if (ds_target := _deepseek_alias(candidate)) is not None and has_prefix_or_suffix:
            return True, ds_target

    # Unresolved gateway prefix (e.g. "openrouter/custom-model-20261201") where a catalog entry shares stem.
    if has_prefix_or_suffix:
        for known_norm, entries in normalized_models.items():
            if known_norm and (known_norm in norm_stripped or norm_stripped in known_norm):
                return True, str(entries[0]["name"])
        for builtin_name in BUILTIN_PRICES:
            if builtin_name in norm_stripped:
                return True, builtin_name

    return False, None


def classify_unpriced_run(
    row: Mapping[str, Any],
    catalog_index: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministically classify one ``cost_usd IS NULL`` ended run into one of 4 mutually exclusive causes."""
    status = str(row.get("status") or "").strip().lower()
    reported_model = str(row.get("model") or "").strip()
    meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
    provider_id, provider = _resolve_provider_for_row(row, catalog_index)

    # 1. Aborted / interrupted / failed with no terminal usage reported.
    if status in _ABORTED_STATUSES and _has_no_reported_tokens(row):
        cause = "aborted_no_result"
        suggested = None
    else:
        # 2. OAuth subscription account (usage-window governed, not USD billed).
        is_oauth = False
        if provider is not None:
            if str(provider.get("auth") or "").lower() == "oauth":
                is_oauth = True
            elif str(provider.get("vendor_type") or "").lower() in _OAUTH_VENDOR_TYPES:
                is_oauth = True
        if (
            str(meta.get("cost_status") or "").lower() == CostStatus.SUBSCRIPTION_UNPRICED.value
            or str(meta.get("billing_basis") or "").lower() == "subscription"
            or str(meta.get("auth") or "").lower() == "oauth"
        ):
            is_oauth = True

        if is_oauth:
            cause = "subscription_oauth"
            suggested = None
        else:
            # 3. Gateway prefix or dated model alias mismatch.
            is_mismatch, suggested = _suggest_canonical_model(reported_model, catalog_index)
            if is_mismatch:
                cause = "model_alias_mismatch"
            else:
                # 4. Remaining priced-account runs lack complete 4-field catalog pricing.
                cause = "missing_catalog_price"

    return {
        "record_id": int(row["id"]),
        "task_id": row.get("task_id"),
        "agent_id": str(row.get("agent_id") or ""),
        "agent_kind": str(row.get("run_kind") or "unknown"),
        "status": status,
        "provider_id": provider_id,
        "model": reported_model or "unknown",
        "suggested_model": suggested,
        "cause": cause,
        "tokens": _total_tokens(row),
        "error_summary": _safe_error_summary(row.get("error")),
        "created_at": row.get("created_at"),
    }


def build_unpriced_diagnosis(
    rows: Sequence[Mapping[str, Any]],
    catalog: Mapping[str, Any],
    *,
    total_ended_runs: int,
    days: int,
    start: datetime,
    end: datetime,
    total_unpriced_runs: int | None = None,
) -> dict[str, Any]:
    """Pure builder for ``POST /api/v1/metrics/unpriced_runs_diagnose``."""
    idx = _index_catalog(catalog)
    classified = [classify_unpriced_run(r, idx) for r in rows]
    by_cause_items: dict[str, list[dict[str, Any]]] = {cause: [] for cause in UNPRICED_CAUSES}
    for item in classified:
        by_cause_items[item["cause"]].append(item)

    causes_detail: list[dict[str, Any]] = []
    offender_counter: Counter[tuple[str, str, str]] = Counter()
    offender_tokens: Counter[tuple[str, str, str]] = Counter()

    for cause in UNPRICED_CAUSES:
        items = by_cause_items[cause]
        group_counts: Counter[tuple[str, str, str | None]] = Counter()
        group_tokens: Counter[tuple[str, str, str | None]] = Counter()
        for it in items:
            if cause == "aborted_no_result":
                gkey = (it["agent_kind"], it["error_summary"] or it["status"], None)
            else:
                gkey = (it["provider_id"] or "unknown", it["model"], it["suggested_model"])
            group_counts[gkey] += 1
            group_tokens[gkey] += it["tokens"]
            okey = (cause, it["provider_id"] or "unknown", it["model"])
            offender_counter[okey] += 1
            offender_tokens[okey] += it["tokens"]

        top_groups = [
            {
                "key": gkey[0],
                "model_or_error": gkey[1],
                "suggested_model": gkey[2],
                "count": count,
                "total_tokens": group_tokens[gkey],
            }
            for gkey, count in group_counts.most_common(10)
        ]
        meta = _REMEDIATION_META[cause]
        causes_detail.append({
            "cause": cause,
            "count": len(items),
            "total_tokens": sum(it["tokens"] for it in items),
            "remediation": meta["remediation"],
            "target_hash": meta["target_hash"],
            "top_groups": top_groups,
            "recent_records": items[:10],
        })

    top_offenders = [
        {
            "cause": okey[0],
            "provider_id": okey[1],
            "model": okey[2],
            "count": count,
            "total_tokens": offender_tokens[okey],
            "target_hash": _REMEDIATION_META[okey[0]]["target_hash"],
        }
        for okey, count in offender_counter.most_common(8)
    ]

    sampled_unpriced_count = len(classified)
    unpriced_total = (
        max(sampled_unpriced_count, int(total_unpriced_runs))
        if total_unpriced_runs is not None
        else sampled_unpriced_count
    )
    rate = round(unpriced_total / total_ended_runs, 4) if total_ended_runs > 0 else 0.0
    sample_truncated = sampled_unpriced_count < unpriced_total
    sample_coverage_rate = (
        round(sampled_unpriced_count / unpriced_total, 4) if unpriced_total > 0 else 1.0
    )
    return {
        "days": days,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "total_ended_runs": total_ended_runs,
        "unpriced_total": unpriced_total,
        "unpriced_rate": rate,
        "sampled_unpriced_count": sampled_unpriced_count,
        "sample_truncated": sample_truncated,
        "sample_coverage_rate": sample_coverage_rate,
        "by_cause": {cause: len(by_cause_items[cause]) for cause in UNPRICED_CAUSES},
        "top_offenders": top_offenders,
        "causes": causes_detail,
    }


def aggregate_bot_memory_telemetry(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Pure aggregator for 4-tier hit rate, 6 deterministic guardrails, false-positive rate, and Tidy-up undo rate."""
    eligible_turns = 0
    injected_turns = 0
    injected_chars_sum = 0
    by_tier: dict[str, int] = {
        "tier1_soul": 0,
        "tier2_hot_memory": 0,
        "tier3_topic": 0,
        "tier4_archive": 0,
    }

    guardrail_counts: dict[str, int] = {k: 0 for k in _GUARDRAIL_KEYS}
    guardrail_total = 0
    fp_overrides = 0

    tidy_runs_total = 0
    tidy_runs_applied = 0
    tidy_runs_skipped = 0
    tidy_actions: dict[str, int] = {k: 0 for k in _TIDY_ACTION_KEYS}
    applied_batches: set[str] = set()
    undone_batches: set[str] = set()
    undo_events_without_batch = 0

    for row in rows:
        kind = str(row.get("event_kind") or "")
        outcome = str(row.get("outcome") or "")
        meta = row.get("meta_json") if isinstance(row.get("meta_json"), Mapping) else {}

        if kind == "prompt_inject":
            eligible_turns += 1
            if outcome == "hit":
                injected_turns += 1
                injected_chars_sum += max(0, int(row.get("injected_chars") or 0))
                tiers = meta.get("tiers")
                if isinstance(tiers, list) and tiers:
                    for t in tiers:
                        if str(t) in by_tier:
                            by_tier[str(t)] += 1
                else:
                    tier = str(row.get("tier") or "")
                    if tier in by_tier:
                        by_tier[tier] += 1
        elif kind == "guardrail_event":
            code = canonical_guardrail_code(row.get("guardrail_code"))
            count = max(1, int(meta.get("count") or 1)) if isinstance(meta.get("count"), int) else 1
            guardrail_total += count
            if code in guardrail_counts:
                guardrail_counts[code] += count
        elif kind == "false_positive_override":
            fp_overrides += 1
        elif kind == "tidy_run":
            tidy_runs_total += 1
            if outcome == "applied":
                tidy_runs_applied += 1
                batch_id = str(row.get("batch_id") or "").strip()
                if batch_id:
                    applied_batches.add(batch_id)
                action_counts = meta.get("action_counts")
                if isinstance(action_counts, Mapping):
                    for ak in _TIDY_ACTION_KEYS:
                        val = action_counts.get(ak)
                        if isinstance(val, int) and val > 0:
                            tidy_actions[ak] += val
            elif outcome == "skipped":
                tidy_runs_skipped += 1
        elif kind == "tidy_undo":
            batch_id = str(row.get("batch_id") or "").strip()
            if batch_id:
                undone_batches.add(batch_id)
            else:
                undo_events_without_batch += 1

    hit_ratio = round(injected_turns / eligible_turns, 4) if eligible_turns > 0 else 0.0
    avg_chars = round(injected_chars_sum / injected_turns, 2) if injected_turns > 0 else 0.0
    budget_util = round(min(1.0, avg_chars / PROMPT_MAX_CHARS), 4) if PROMPT_MAX_CHARS > 0 and injected_turns > 0 else 0.0
    fp_rate = round(fp_overrides / guardrail_total, 4) if guardrail_total > 0 else 0.0
    batches_applied = max(tidy_runs_applied, len(applied_batches))
    batches_undone = len(undone_batches) + undo_events_without_batch
    undo_rate = round(batches_undone / batches_applied, 4) if batches_applied > 0 else 0.0

    return {
        "hit_rate": {
            "eligible_turns": eligible_turns,
            "injected_turns": injected_turns,
            "ratio": hit_ratio,
            "by_tier": by_tier,
            "avg_injected_chars": avg_chars,
            "budget_utilization_ratio": budget_util,
        },
        "guardrails": {
            "total_events": guardrail_total,
            "by_guardrail": guardrail_counts,
            "false_positive_overrides": fp_overrides,
            "false_positive_rate": fp_rate,
        },
        "tidy_up": {
            "runs_total": tidy_runs_total,
            "runs_applied": tidy_runs_applied,
            "runs_skipped": tidy_runs_skipped,
            "actions_total": tidy_actions,
            "batches_applied": batches_applied,
            "batches_undone": batches_undone,
            "undo_rate": undo_rate,
        },
    }


def _cost_per_completed_task(task_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize cost per completed task split by billing basis; never treat NULL/unpriced as $0."""
    completed = [r for r in task_rows if r.get("last") and str(r.get("outcome") or "") == "completed"]
    out: dict[str, Any] = {}
    for basis, col in (("provider_priced", "provider_priced_usd"), ("equivalent", "equivalent_usd")):
        known_vals: list[float] = []
        unknown = 0
        for row in completed:
            unpriced = int(row.get("unpriced_runs") or 0)
            val = row.get(col)
            if unpriced > 0 or val is None:
                unknown += 1
            else:
                known_vals.append(float(val))
        n_known = len(known_vals)
        mean_usd = round(sum(known_vals) / n_known, 6) if n_known > 0 else None
        if unknown > 0:
            status = CostStatus.UNKNOWN.value
        else:
            status = CostStatus.KNOWN.value
        out[basis] = {
            "mean_usd": mean_usd,
            "n_known": n_known,
            "unknown": unknown,
            "cost_status": status,
        }
    return out


async def diagnose_unpriced_runs(
    days: int = 7,
    *,
    project_id: str | None = None,
    limit: int = 500,
    now: datetime | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Diagnose ended ``cost_usd IS NULL`` runs in the last ``days`` days into 4 deterministic causes."""
    clean_days = max(1, min(int(days), 90))
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=clean_days)
    rows, (total_ended, total_unpriced), catalog = await asyncio.gather(
        db_il.unpriced_run_rows(start, end, project_id=project_id, limit=limit, pool=pool),
        db_il.ended_llm_run_counts(start, end, project_id=project_id, pool=pool),
        db_il.pricing_catalog_snapshot(pool=pool),
    )
    return build_unpriced_diagnosis(
        rows,
        catalog,
        total_ended_runs=total_ended,
        total_unpriced_runs=total_unpriced,
        days=clean_days,
        start=start,
        end=end,
    )


async def compute_intelligence_loop(
    days: int = 7,
    *,
    project_id: str | None = None,
    bot_id: str | None = None,
    runtime_root: str | Path | None = None,
    now: datetime | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """Compute the unified M3 Track A intelligence-loop observability payload."""
    clean_days = max(1, min(int(days), 90))
    end = now or datetime.now(timezone.utc)
    start = end - timedelta(days=clean_days)
    comparison_start = start - timedelta(days=clean_days * metrics.COMPARISON_FACTOR)

    (
        outcome_view,
        task_rows,
        unpriced_diag,
        telemetry_rows,
        routing_health,
        export_counts,
        candidates,
        bot_collab,
    ) = await asyncio.gather(
        metrics.compute(clean_days, metrics.Filters(project=project_id), now=end, pool=pool),
        db_il.completed_task_cost_rows(start, end, project_id=project_id, pool=pool),
        diagnose_unpriced_runs(clean_days, project_id=project_id, now=end, pool=pool),
        db_il.bot_memory_telemetry_rows(start, end, bot_id=bot_id, pool=pool),
        db_il.routing_health_summary(start, end, project_id=project_id, pool=pool),
        db_il.eval_flywheel_export_counts(pool=pool),
        db_il.list_failure_rework_candidates(start, end, project_id=project_id, limit=20, pool=pool),
        db_collab_metrics.bot_collab_overview(days=clean_days, bot_id=bot_id, now=end, pool=pool),
    )

    steps_view = outcome_view.get("steps") if isinstance(outcome_view.get("steps"), Mapping) else {}
    first_pass = steps_view.get("first_pass_rate", {"insufficient": True, "n": 0})
    attempts_per = steps_view.get(
        "attempts_per_accepted_step",
        {"n": 0, "mean": None, "buckets": {"1": 0, "2": 0, "3": 0, "4+": 0}},
    )

    captured_local = 0
    if runtime_root is not None:
        try:
            captured_local = len(await eval_flywheel.list_cases(runtime_root, limit=eval_flywheel.MAX_LIST_LIMIT))
        except Exception:
            captured_local = 0

    return {
        "days": clean_days,
        "filters": {"project_id": project_id, "bot_id": bot_id},
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": clean_days,
            "comparison_start": comparison_start.isoformat(),
            "comparison_end": start.isoformat(),
        },
        "task_quality": {
            "first_pass_rate": first_pass,
            "mean_attempts_per_accepted": attempts_per,
            "cost_per_completed_task": _cost_per_completed_task(task_rows),
            "unpriced_runs": {
                "total": unpriced_diag["unpriced_total"],
                "rate": unpriced_diag["unpriced_rate"],
                "sampled_count": unpriced_diag["sampled_unpriced_count"],
                "sample_truncated": unpriced_diag["sample_truncated"],
                "sample_coverage_rate": unpriced_diag["sample_coverage_rate"],
                "by_cause": unpriced_diag["by_cause"],
                "top_offenders": unpriced_diag["top_offenders"],
            },
        },
        "bot_memory": aggregate_bot_memory_telemetry(telemetry_rows),
        "smart_routing_health": {
            "routed_turns": routing_health["routed_turns"],
            "fast_share": routing_health["fast_share"],
            "active_open_circuits": routing_health["active_open_circuits"],
            "circuit_breaks_in_window": routing_health["circuit_breaks_in_window"],
            "estimated_savings_usd": routing_health["estimated_savings_usd"],
        },
        "eval_flywheel": {
            "captured_cases_total": max(captured_local, export_counts["total_exports"]),
            "exported_repo_cases_total": export_counts["repo_exports"],
            "last_smoke_pass_rate": export_counts["last_smoke_pass_rate"],
            "pending_circuit_break_leads": routing_health["pending_circuit_break_leads"],
            "candidates": candidates,
        },
        "bot_collab": bot_collab,
    }
