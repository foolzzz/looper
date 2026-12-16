"""Oncall 30s Three-Diagnostics War-Room & Pre-Meeting 5-Min Context Brief.

Deterministic, zero-model synthesis (RFC 0001 compliant) that concurrently
aggregates local operational state (System Incidents, EntityWatches, recent
Tasks, Inbound Events, and Work Ledger items) under a strict ``asyncio.timeout``
budget with graceful partial degradation if any source is slow or unavailable.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ..db import (
    digital_employee_autonomy as db_autonomy,
    inbound_bus_and_learning as db_inbound,
    ledger as db_ledger,
    system_incidents as db_incidents,
    tasks as db_tasks,
)
from .log_redaction import redact_diagnostic

MAX_WARROOM_BUDGET_SECONDS = 30.0
DEFAULT_WARROOM_BUDGET_SECONDS = 30.0
DEFAULT_WARROOM_LOOKBACK_HOURS = 24
DEFAULT_BRIEF_LOOKBACK_HOURS = 48
DEFAULT_BRIEF_TIMEOUT_SECONDS = 15.0
MAX_HEADLINE_CHARS = 200
MAX_LOOKBACK_HOURS = 336

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{1,}|[\u4e00-\u9fff]{2,}")
_SEVERITY_WEIGHT = {"critical": 4, "error": 3, "warn": 2, "info": 1}
_ATTENTION_TASK_STATUSES = frozenset({"failed", "stopped", "waiting_user", "awaiting_budget"})
_BLOCKED_TASK_STATUSES = frozenset({"waiting_user", "awaiting_budget"})
_ACTIVE_WATCH_RISK_STATES = frozenset({"circuit_broken", "human_takeover_paused", "waiting_gate"})


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _clean_text(value: Any, *, max_len: int = 240) -> str:
    raw = " ".join(str(value or "").split()).strip()
    if not raw:
        return ""
    redacted = redact_diagnostic(raw)
    if len(redacted) <= max_len:
        return redacted
    return redacted[: max_len - 1].rstrip() + "…"


def _extract_tokens(text: str) -> set[str]:
    lowered = text.lower()
    return {tok for tok in _TOKEN_RE.findall(lowered) if len(tok) >= 2}


def _keyword_score(tokens: set[str], *fields: Any) -> int:
    if not tokens:
        return 0
    haystack = " ".join(str(f or "") for f in fields).lower()
    if not haystack.strip():
        return 0
    return sum(1 for tok in tokens if tok in haystack)


def _clamp_lookback(hours: int, *, default: int) -> int:
    if isinstance(hours, bool) or not isinstance(hours, int):
        return default
    return max(1, min(hours, MAX_LOOKBACK_HOURS))


def _clamp_timeout(timeout_seconds: float, *, maximum: float) -> float:
    try:
        value = float(timeout_seconds)
    except (TypeError, ValueError):
        return maximum
    return max(0.05, min(value, maximum))


def _cap_text(text: str, limit: int) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    if limit <= 1:
        return cleaned[:limit]
    return cleaned[: limit - 1].rstrip(" ,;:-—·") + "…"


async def _gather_bounded(
    fetchers: Mapping[str, Callable[[], Awaitable[Any]]],
    *,
    timeout_seconds: float,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run named async fetchers concurrently under ``asyncio.timeout`` with partial degradation."""
    tasks_map: dict[str, asyncio.Task[Any]] = {
        name: asyncio.create_task(fn()) for name, fn in fetchers.items()
    }
    try:
        async with asyncio.timeout(timeout_seconds):
            if tasks_map:
                await asyncio.wait(tasks_map.values())
    except TimeoutError:
        pass

    results: dict[str, Any] = {}
    degraded: list[dict[str, str]] = []
    for name, task in tasks_map.items():
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            degraded.append({"source": name, "reason": f"timed out after {timeout_seconds:.2f}s"})
            results[name] = []
        elif task.cancelled():
            degraded.append({"source": name, "reason": "cancelled"})
            results[name] = []
        else:
            exc = task.exception()
            if exc is not None:
                degraded.append({"source": name, "reason": _clean_text(f"{type(exc).__name__}: {exc}", max_len=160)})
                results[name] = []
            else:
                results[name] = task.result()
    return results, degraded


async def _fetch_ledger_open(project_id: str | None, manager_id: str | None) -> list[dict[str, Any]]:
    scope = manager_id.strip() if isinstance(manager_id, str) and manager_id.strip() else "all"
    items, _more = await db_ledger.list_items(
        status="open",
        project_id=project_id,
        manager_id=scope,
        limit=30,
    )
    return items


async def generate_warroom(
    *,
    manager_id: str | None = None,
    project_id: str | None = None,
    symptom: str = "",
    lookback_hours: int = DEFAULT_WARROOM_LOOKBACK_HOURS,
    timeout_seconds: float = DEFAULT_WARROOM_BUDGET_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate a bounded (<= 30s) Oncall Three-Diagnostics stop-loss war-room card."""
    started = time.monotonic()
    ts_now = _utc_now(now)
    hours = _clamp_lookback(lookback_hours, default=DEFAULT_WARROOM_LOOKBACK_HOURS)
    cutoff = ts_now - timedelta(hours=hours)
    budget = _clamp_timeout(timeout_seconds, maximum=MAX_WARROOM_BUDGET_SECONDS)
    mgr_filter = manager_id.strip() if isinstance(manager_id, str) and manager_id.strip() else None
    proj_filter = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    symptom_clean = _clean_text(symptom, max_len=400)
    symptom_tokens = _extract_tokens(symptom_clean)

    raw, degraded_sources = await _gather_bounded(
        {
            "incidents": lambda: db_incidents.list_incidents(limit=50),
            "watches": lambda: db_autonomy.list_watches(mgr_filter),
            "tasks": lambda: db_tasks.list_tasks(limit=50, project_id=proj_filter, manager_id=mgr_filter),
            "inbound_events": lambda: db_inbound.list_inbound_events(mgr_filter, limit=30),
        },
        timeout_seconds=budget,
    )

    incidents_all: list[dict[str, Any]] = list(raw.get("incidents") or [])
    watches_all: list[dict[str, Any]] = list(raw.get("watches") or [])
    tasks_all: list[dict[str, Any]] = list(raw.get("tasks") or [])
    events_all: list[dict[str, Any]] = list(raw.get("inbound_events") or [])

    # Active incidents + recently seen within lookback.
    active_incidents = [inc for inc in incidents_all if inc.get("state") in ("open", "acknowledged")]
    recent_incidents = [
        inc
        for inc in incidents_all
        if inc.get("state") in ("open", "acknowledged")
        or ((_parse_ts(inc.get("last_seen_at")) or ts_now) >= cutoff)
    ]

    # Watches that are non-resolved.
    active_watches = [w for w in watches_all if w.get("state") != "resolved"]
    risk_watches = [
        w
        for w in active_watches
        if w.get("state") in _ACTIVE_WATCH_RISK_STATES or bool(w.get("human_takeover"))
    ]

    # Tasks that are failed/stopped/blocked (keep active blockers regardless of age; failed/stopped within lookback).
    affected_tasks_raw: list[dict[str, Any]] = []
    for task in tasks_all:
        status = str(task.get("status") or "")
        if status not in _ATTENTION_TASK_STATUSES:
            continue
        updated = _parse_ts(task.get("updated_at")) or _parse_ts(task.get("created_at"))
        if status in _BLOCKED_TASK_STATUSES or updated is None or updated >= cutoff:
            affected_tasks_raw.append(task)

    # --- 1. Authenticity (真实性) ---
    severity_counts: dict[str, int] = {"critical": 0, "error": 0, "warn": 0, "info": 0}
    source_counts: Counter[str] = Counter()
    open_count = 0
    ack_count = 0
    repeat_patterns: list[dict[str, Any]] = []

    for inc in active_incidents:
        sev = str(inc.get("severity") or "info").lower()
        if sev in severity_counts:
            severity_counts[sev] += 1
        src = str(inc.get("source") or "unknown")
        source_counts[src] += 1
        if inc.get("state") == "open":
            open_count += 1
        elif inc.get("state") == "acknowledged":
            ack_count += 1
        occ = int(inc.get("occurrences") or 1)
        if occ >= 2:
            repeat_patterns.append({
                "incident_id": str(inc.get("incident_id") or ""),
                "component": _clean_text(inc.get("component"), max_len=80),
                "dedup_key": _clean_text(inc.get("dedup_key"), max_len=120),
                "occurrences": occ,
                "severity": sev,
                "summary": _clean_text(inc.get("summary"), max_len=180),
            })

    repeat_patterns.sort(key=lambda r: (-_SEVERITY_WEIGHT.get(r["severity"], 0), -r["occurrences"], r["incident_id"]))
    repeat_patterns = repeat_patterns[:8]

    critical_or_error = severity_counts["critical"] + severity_counts["error"]
    failed_task_count = sum(1 for t in affected_tasks_raw if t.get("status") in ("failed", "stopped"))
    circuit_broken_count = sum(1 for w in risk_watches if w.get("state") == "circuit_broken")

    if critical_or_error > 0 or circuit_broken_count > 0:
        verdict = "confirmed_incident"
    elif active_incidents or failed_task_count > 0 or risk_watches or symptom_clean:
        verdict = "elevated_signal"
    else:
        verdict = "no_active_alerts"

    if verdict == "confirmed_incident":
        auth_summary = (
            f"Confirmed active alert load: {len(active_incidents)} active incident(s) "
            f"({severity_counts['critical']} critical, {severity_counts['error']} error), "
            f"{circuit_broken_count} circuit-broken watch(es), {failed_task_count} failed/stopped task(s)."
        )
    elif verdict == "elevated_signal":
        auth_summary = (
            f"Elevated operational signal: {len(active_incidents)} active incident(s), "
            f"{len(risk_watches)} watch(es) needing attention, {len(affected_tasks_raw)} impacted task(s)."
        )
    else:
        auth_summary = (
            f"No active incidents, circuit-broken watches, or failed tasks detected in the last {hours}h."
        )

    authenticity = {
        "verdict": verdict,
        "active_incident_count": len(active_incidents),
        "recent_incident_count": len(recent_incidents),
        "open_incident_count": open_count,
        "acknowledged_incident_count": ack_count,
        "critical_or_error_count": critical_or_error,
        "severity_breakdown": severity_counts,
        "source_breakdown": dict(sorted(source_counts.items())),
        "repeat_patterns": repeat_patterns,
        "summary": auth_summary,
    }

    # --- 2. Blast Radius (影响面) ---
    project_stats: dict[str, dict[str, Any]] = {}
    affected_tasks: list[dict[str, Any]] = []
    for task in affected_tasks_raw[:12]:
        pid = str(task.get("project_id") or "")
        pname = _clean_text(task.get("project_name") or pid or "unknown", max_len=80)
        status = str(task.get("status") or "")
        entry = project_stats.setdefault(
            pid or pname,
            {"project_id": pid, "project_name": pname, "failed_count": 0, "blocked_count": 0},
        )
        if status in ("failed", "stopped"):
            entry["failed_count"] += 1
        elif status in _BLOCKED_TASK_STATUSES:
            entry["blocked_count"] += 1
        affected_tasks.append({
            "task_id": str(task.get("id") or ""),
            "title": _clean_text(task.get("name") or task.get("title") or task.get("id"), max_len=120),
            "status": status,
            "project_id": pid,
            "project_name": pname,
            "fail_kind": str(task.get("fail_kind") or ""),
            "error": _clean_text(task.get("error"), max_len=180),
        })

    affected_components = sorted(
        {
            _clean_text(inc.get("component"), max_len=80)
            for inc in active_incidents
            if str(inc.get("component") or "").strip()
        }
    )

    affected_watches = [
        {
            "watch_id": str(w.get("watch_id") or ""),
            "entity_kind": _clean_text(w.get("entity_kind"), max_len=40),
            "entity_ref": _clean_text(w.get("entity_ref"), max_len=120),
            "state": str(w.get("state") or ""),
            "attempt_count": int(w.get("attempt_count") or 0),
            "max_attempts": int(w.get("max_attempts") or 3),
            "human_takeover": bool(w.get("human_takeover", False)),
        }
        for w in (risk_watches or active_watches)[:10]
    ]

    if severity_counts["critical"] > 0 or (severity_counts["error"] >= 3 and failed_task_count >= 2):
        severity_tier = "P0"
    elif severity_counts["error"] > 0 or circuit_broken_count > 0 or failed_task_count >= 2:
        severity_tier = "P1"
    elif severity_counts["warn"] > 0 or affected_tasks or risk_watches:
        severity_tier = "P2"
    else:
        severity_tier = "P3"

    affected_projects = sorted(
        project_stats.values(),
        key=lambda p: (-(p["failed_count"] + p["blocked_count"]), p["project_name"].lower()),
    )

    blast_summary = (
        f"Tier {severity_tier}: {len(affected_components)} component(s), "
        f"{len(affected_projects)} project(s), {len(affected_watches)} watch(es), "
        f"{len(affected_tasks)} task(s) impacted."
    )
    blast_radius = {
        "severity_tier": severity_tier,
        "affected_projects": affected_projects,
        "affected_components": affected_components,
        "affected_watches": affected_watches,
        "affected_tasks": affected_tasks,
        "summary": blast_summary,
    }

    # --- 3. Root Cause Hypotheses (根因假设) ---
    scored_hypotheses: list[tuple[int, dict[str, Any]]] = []

    for inc in active_incidents:
        sev = str(inc.get("severity") or "info").lower()
        occ = int(inc.get("occurrences") or 1)
        comp = _clean_text(inc.get("component") or "system", max_len=80)
        summary = _clean_text(inc.get("summary") or "Active incident", max_len=180)
        kw_hits = _keyword_score(symptom_tokens, comp, summary, inc.get("source"), inc.get("dedup_key"))
        score = _SEVERITY_WEIGHT.get(sev, 1) * 20 + min(occ, 20) * 2 + kw_hits * 15
        confidence = "high" if sev in ("critical", "error") and (occ >= 2 or kw_hits > 0) else (
            "medium" if sev in ("critical", "error") else "low"
        )
        evidence = [
            f"Incident {inc.get('incident_id')} ({sev}, state={inc.get('state')}, occurrences={occ})",
            f"Source: {inc.get('source')} / component: {comp}",
        ]
        if kw_hits > 0:
            evidence.append(f"Correlates with reported symptom ({kw_hits} keyword match(es))")
        scored_hypotheses.append((
            score,
            {
                "confidence": confidence,
                "category": "incident",
                "title": f"{comp}: {summary}",
                "evidence": evidence,
                "refs": [str(inc.get("incident_id") or "")],
            },
        ))

    # Group failed tasks by fail_kind to avoid duplicating identical failure causes.
    fail_groups: dict[str, list[dict[str, Any]]] = {}
    for task in affected_tasks:
        if task["status"] not in ("failed", "stopped"):
            continue
        fkey = task["fail_kind"] or "execution_error"
        fail_groups.setdefault(fkey, []).append(task)

    for fkey, group in fail_groups.items():
        sample = group[0]
        kw_hits = _keyword_score(symptom_tokens, fkey, sample["title"], sample["error"], sample["project_name"])
        score = 30 + min(len(group), 10) * 6 + kw_hits * 12
        confidence = "high" if len(group) >= 2 or fkey in ("quota_exhausted", "task_budget", "environment") else "medium"
        title_map = {
            "quota_exhausted": f"Provider quota exhausted across {len(group)} task(s)",
            "task_budget": f"Task spend budget cap reached on {len(group)} task(s)",
            "environment": f"Runtime environment failure on {len(group)} task(s)",
        }
        title = title_map.get(
            fkey,
            f"Repeated task failure ({len(group)} task(s)): {sample['title']}",
        )
        evidence = [f"{len(group)} task(s) in failed/stopped state (kind={fkey})"]
        if sample["error"]:
            evidence.append(f"Latest error: {sample['error']}")
        scored_hypotheses.append((
            score,
            {
                "confidence": confidence,
                "category": "task_failure",
                "title": title,
                "evidence": evidence,
                "refs": [t["task_id"] for t in group[:5] if t["task_id"]],
            },
        ))

    for w in risk_watches[:4]:
        state = str(w.get("state") or "")
        entity_ref = _clean_text(w.get("entity_ref"), max_len=120)
        kw_hits = _keyword_score(symptom_tokens, entity_ref, w.get("entity_kind"), state)
        score = (45 if state == "circuit_broken" else 25) + kw_hits * 10
        scored_hypotheses.append((
            score,
            {
                "confidence": "high" if state == "circuit_broken" else "medium",
                "category": "entity_watch",
                "title": f"EntityWatch {entity_ref} is {state} ({w.get('attempt_count', 0)}/{w.get('max_attempts', 3)} attempts)",
                "evidence": [
                    f"Watch {w.get('watch_id')} ({w.get('entity_kind')}) state={state}",
                    "3-strike auto-remediation breaker tripped" if state == "circuit_broken" else "Paused or awaiting gate approval",
                ],
                "refs": [str(w.get("watch_id") or "")],
            },
        ))

    # Surface recent human-takeover or self-loop inbound events if relevant.
    notable_events = [
        ev for ev in events_all if ev.get("decision") in ("human_takeover_paused", "self_loop_ignored")
    ]
    if notable_events:
        ev0 = notable_events[0]
        scored_hypotheses.append((
            18,
            {
                "confidence": "low",
                "category": "inbound_event",
                "title": f"{len(notable_events)} inbound event(s) paused or blocked ({ev0.get('decision')})",
                "evidence": [f"Latest subject: {_clean_text(ev0.get('subject_key') or ev0.get('source_ref'), max_len=120)}"],
                "refs": [str(ev.get("event_id") or "") for ev in notable_events[:3] if ev.get("event_id")],
            },
        ))

    if symptom_clean and not scored_hypotheses:
        scored_hypotheses.append((
            10,
            {
                "confidence": "low",
                "category": "symptom_uncorrelated",
                "title": f"Reported symptom has no local incident/watch match yet: {_cap_text(symptom_clean, 100)}",
                "evidence": ["No matching active incident, failed task, or circuit-broken watch found locally."],
                "refs": [],
            },
        ))

    scored_hypotheses.sort(key=lambda item: (-item[0], item[1]["title"]))
    root_cause_hypotheses = [
        {"rank": idx, **item}
        for idx, (_score, item) in enumerate(scored_hypotheses[:6], start=1)
    ]

    # --- 4. Stop-Loss Actions (止损建议) ---
    stop_loss_actions: list[dict[str, Any]] = []

    for inc in sorted(
        active_incidents,
        key=lambda r: (-_SEVERITY_WEIGHT.get(str(r.get("severity") or "info").lower(), 0), -int(r.get("occurrences") or 1)),
    )[:3]:
        sev = str(inc.get("severity") or "info").lower()
        remediation = _clean_text(inc.get("remediation"), max_len=200)
        comp = _clean_text(inc.get("component") or "system", max_len=80)
        inc_id = str(inc.get("incident_id") or "")
        stop_loss_actions.append({
            "priority": "P0" if sev == "critical" else ("P1" if sev == "error" else "P2"),
            "action_type": "incident_mitigation",
            "title": f"Contain {comp} incident ({inc_id})",
            "detail": remediation or f"Acknowledge incident {inc_id}, halt affected automation, and verify upstream health.",
            "target_ref": inc_id,
            "requires_confirmation": sev in ("critical", "error"),
        })

    for w in risk_watches[:2]:
        state = str(w.get("state") or "")
        wid = str(w.get("watch_id") or "")
        eref = _clean_text(w.get("entity_ref"), max_len=100)
        if state == "circuit_broken":
            stop_loss_actions.append({
                "priority": "P1",
                "action_type": "watch_triage",
                "title": f"Inspect circuit-broken watch {eref}",
                "detail": "Review the 3 failed remediation attempts before resetting the breaker to prevent oscillation.",
                "target_ref": wid,
                "requires_confirmation": True,
            })
        elif state == "waiting_gate":
            stop_loss_actions.append({
                "priority": "P2",
                "action_type": "gate_review",
                "title": f"Verify fingerprint and decide gate for {eref}",
                "detail": "Confirm entity fingerprint has not drifted before approving or rejecting the gated action.",
                "target_ref": wid,
                "requires_confirmation": True,
            })

    if "quota_exhausted" in fail_groups:
        stop_loss_actions.append({
            "priority": "P1",
            "action_type": "quota_failover",
            "title": "Switch or cool down exhausted provider account",
            "detail": "Check Provider Pool usage/cooldowns and rotate to a healthy profile before restarting failed tasks.",
            "target_ref": fail_groups["quota_exhausted"][0]["task_id"],
            "requires_confirmation": True,
        })
    elif failed_task_count > 0:
        first_failed = next(t for t in affected_tasks if t["status"] in ("failed", "stopped"))
        stop_loss_actions.append({
            "priority": "P2",
            "action_type": "task_triage",
            "title": f"Triage {failed_task_count} failed/stopped task(s)",
            "detail": f"Inspect failure logs for {first_failed['task_id']} ({first_failed['title']}) before retrying.",
            "target_ref": first_failed["task_id"],
            "requires_confirmation": False,
        })

    if degraded_sources:
        names = ", ".join(d["source"] for d in degraded_sources)
        stop_loss_actions.append({
            "priority": "P2",
            "action_type": "source_verification",
            "title": f"Verify degraded data source(s): {names}",
            "detail": "One or more telemetry stores timed out or errored during the 30s war-room window; check DB/service health.",
            "target_ref": names,
            "requires_confirmation": False,
        })

    if not stop_loss_actions:
        stop_loss_actions.append({
            "priority": "P3",
            "action_type": "monitor",
            "title": "No immediate stop-loss required; continue passive monitoring",
            "detail": "System incidents, watches, and tasks appear healthy. Capture external metrics/logs if user-reported symptoms persist.",
            "target_ref": mgr_filter or "system",
            "requires_confirmation": False,
        })

    elapsed_ms = int((time.monotonic() - started) * 1000)

    # --- Copyable Markdown Summary ---
    md_lines: list[str] = [
        f"# Oncall Three-Diagnostics War-Room ({severity_tier})",
        f"- Generated: `{ts_now.isoformat()}` | Window: `{hours}h` | Elapsed: `{elapsed_ms}ms` (budget `{budget:.0f}s`)",
    ]
    if symptom_clean:
        md_lines.append(f"- Symptom: {symptom_clean}")
    if degraded_sources:
        md_lines.append(
            "- Degraded sources (partial): "
            + ", ".join(f"`{d['source']}` ({d['reason']})" for d in degraded_sources)
        )
    md_lines.extend([
        "",
        "## 1. Authenticity (真实性)",
        f"- Verdict: `{verdict}` — {auth_summary}",
        f"- Severities: critical={severity_counts['critical']}, error={severity_counts['error']}, "
        f"warn={severity_counts['warn']}, info={severity_counts['info']}",
    ])
    if repeat_patterns:
        md_lines.append("- Repeat patterns:")
        for rp in repeat_patterns[:5]:
            md_lines.append(f"  - `{rp['incident_id']}` [{rp['severity']}] {rp['component']} ×{rp['occurrences']}: {rp['summary']}")

    md_lines.extend([
        "",
        "## 2. Blast Radius (影响面)",
        f"- {blast_summary}",
    ])
    if affected_components:
        md_lines.append(f"- Components: {', '.join(affected_components)}")
    if affected_projects:
        md_lines.append(
            "- Projects: "
            + ", ".join(
                f"{p['project_name']} (failed={p['failed_count']}, blocked={p['blocked_count']})"
                for p in affected_projects[:5]
            )
        )
    if affected_watches:
        md_lines.append(
            "- Watches: "
            + ", ".join(f"{w['entity_ref']} [{w['state']}]" for w in affected_watches[:5])
        )

    md_lines.extend([
        "",
        "## 3. Root Cause Hypotheses (根因假设)",
    ])
    if root_cause_hypotheses:
        for h in root_cause_hypotheses:
            refs_txt = f" ({', '.join(h['refs'])})" if h["refs"] else ""
            md_lines.append(f"{h['rank']}. [{h['confidence']}] {h['title']}{refs_txt}")
    else:
        md_lines.append("- None identified from local operational stores.")

    md_lines.extend([
        "",
        "## 4. Stop-Loss Actions (止损建议)",
    ])
    for act in stop_loss_actions:
        gate_note = " [confirm]" if act["requires_confirmation"] else ""
        md_lines.append(f"- **[{act['priority']}] {act['title']}**{gate_note}: {act['detail']}")

    markdown = "\n".join(md_lines)

    return {
        "generated_at": ts_now.isoformat(),
        "elapsed_ms": elapsed_ms,
        "budget_seconds": budget,
        "partial": bool(degraded_sources),
        "degraded_sources": degraded_sources,
        "manager_id": mgr_filter,
        "project_id": proj_filter,
        "symptom": symptom_clean,
        "lookback_hours": hours,
        "authenticity": authenticity,
        "blast_radius": blast_radius,
        "root_cause_hypotheses": root_cause_hypotheses,
        "stop_loss_actions": stop_loss_actions,
        "markdown": markdown,
    }


async def generate_meeting_brief(
    *,
    title: str = "",
    topic: str = "",
    manager_id: str | None = None,
    project_id: str | None = None,
    participants: Sequence[str] = (),
    lookback_hours: int = DEFAULT_BRIEF_LOOKBACK_HOURS,
    timeout_seconds: float = DEFAULT_BRIEF_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Generate a pre-meeting 5-min context brief with a strict <= 200-char headline."""
    ts_now = _utc_now(now)
    hours = _clamp_lookback(lookback_hours, default=DEFAULT_BRIEF_LOOKBACK_HOURS)
    cutoff = ts_now - timedelta(hours=hours)
    budget = _clamp_timeout(timeout_seconds, maximum=MAX_WARROOM_BUDGET_SECONDS)

    clean_title = _clean_text(title, max_len=120)
    clean_topic = _clean_text(topic, max_len=300)
    mgr_filter = manager_id.strip() if isinstance(manager_id, str) and manager_id.strip() else None
    proj_filter = project_id.strip() if isinstance(project_id, str) and project_id.strip() else None
    clean_participants = [
        _clean_text(p, max_len=60) for p in (participants or ()) if str(p or "").strip()
    ][:20]

    query_tokens = _extract_tokens(" ".join([clean_title, clean_topic, *clean_participants]))

    raw, degraded_sources = await _gather_bounded(
        {
            "tasks": lambda: db_tasks.list_tasks(limit=50, project_id=proj_filter, manager_id=mgr_filter),
            "watches": lambda: db_autonomy.list_watches(mgr_filter),
            "incidents": lambda: db_incidents.list_incidents(limit=30),
            "ledger_items": lambda: _fetch_ledger_open(proj_filter, mgr_filter),
        },
        timeout_seconds=budget,
    )

    tasks_all: list[dict[str, Any]] = list(raw.get("tasks") or [])
    watches_all: list[dict[str, Any]] = list(raw.get("watches") or [])
    incidents_all: list[dict[str, Any]] = list(raw.get("incidents") or [])
    ledger_all: list[dict[str, Any]] = list(raw.get("ledger_items") or [])

    def _within_window(item: Mapping[str, Any], *keys: str) -> bool:
        for key in keys:
            parsed = _parse_ts(item.get(key))
            if parsed is not None:
                return parsed >= cutoff
        return True

    def _rank_items(items: Sequence[dict[str, Any]], text_fn: Callable[[dict[str, Any]], tuple[Any, ...]]) -> list[dict[str, Any]]:
        if not query_tokens:
            return list(items)
        scored = [(_keyword_score(query_tokens, *text_fn(item)), idx, item) for idx, item in enumerate(items)]
        matched = [row for row in scored if row[0] > 0]
        if matched:
            matched.sort(key=lambda r: (-r[0], r[1]))
            rest = [row for row in scored if row[0] == 0]
            return [r[2] for r in matched] + [r[2] for r in rest]
        return list(items)

    ranked_tasks = _rank_items(
        tasks_all,
        lambda t: (t.get("name"), t.get("title"), t.get("requirement"), t.get("project_name"), t.get("error")),
    )
    ranked_watches = _rank_items(
        watches_all,
        lambda w: (w.get("entity_kind"), w.get("entity_ref"), w.get("state")),
    )
    ranked_incidents = _rank_items(
        incidents_all,
        lambda i: (i.get("component"), i.get("summary"), i.get("source"), i.get("remediation")),
    )
    ranked_ledger = _rank_items(
        ledger_all,
        lambda l: (l.get("title"), l.get("detail"), l.get("owner"), l.get("kind")),
    )

    # 1. Recent progress
    recent_progress: list[str] = []
    for task in ranked_tasks:
        status = str(task.get("status") or "")
        if status in ("completed", "running", "executing", "verifying", "planning") and _within_window(
            task, "updated_at", "completed_at", "created_at"
        ):
            name = _clean_text(task.get("name") or task.get("title") or task.get("id"), max_len=90)
            proj = _clean_text(task.get("project_name") or "", max_len=40)
            proj_suffix = f" ({proj})" if proj else ""
            recent_progress.append(f"[{status}] {name}{proj_suffix}")
        if len(recent_progress) >= 5:
            break
    for w in ranked_watches:
        if w.get("state") == "resolved" and _within_window(w, "updated_at", "created_at"):
            recent_progress.append(
                f"[watch resolved] {_clean_text(w.get('entity_kind'), max_len=30)} {_clean_text(w.get('entity_ref'), max_len=90)}"
            )
        if len(recent_progress) >= 6:
            break

    # 2. Open risks
    open_risks: list[str] = []
    for inc in ranked_incidents:
        if inc.get("state") in ("open", "acknowledged"):
            open_risks.append(
                f"[incident/{inc.get('severity')}] {_clean_text(inc.get('component'), max_len=40)}: "
                f"{_clean_text(inc.get('summary'), max_len=110)}"
            )
        if len(open_risks) >= 3:
            break
    for task in ranked_tasks:
        if task.get("status") in ("failed", "stopped") and _within_window(task, "updated_at", "created_at"):
            name = _clean_text(task.get("name") or task.get("title") or task.get("id"), max_len=80)
            err = _clean_text(task.get("error"), max_len=80)
            detail = f" — {err}" if err else ""
            open_risks.append(f"[task {task.get('status')}] {name}{detail}")
        if len(open_risks) >= 5:
            break
    for w in ranked_watches:
        if w.get("state") in ("circuit_broken", "human_takeover_paused") or w.get("human_takeover"):
            open_risks.append(
                f"[watch {w.get('state')}] {_clean_text(w.get('entity_ref'), max_len=90)} "
                f"({w.get('attempt_count', 0)}/{w.get('max_attempts', 3)})"
            )
        if len(open_risks) >= 6:
            break
    for item in ranked_ledger:
        if item.get("overdue") and len(open_risks) < 6:
            open_risks.append(f"[overdue {item.get('id')}] {_clean_text(item.get('title'), max_len=100)}")

    # 3. Decisions needed
    decisions_needed: list[str] = []
    for task in ranked_tasks:
        if task.get("status") in _BLOCKED_TASK_STATUSES:
            name = _clean_text(task.get("name") or task.get("title") or task.get("id"), max_len=90)
            decisions_needed.append(f"[gate/{task.get('status')}] {name}")
        if len(decisions_needed) >= 3:
            break
    for w in ranked_watches:
        if w.get("state") == "waiting_gate" and len(decisions_needed) < 4:
            decisions_needed.append(f"[watch gate] Approve/reject action on {_clean_text(w.get('entity_ref'), max_len=90)}")
    for item in ranked_ledger:
        if item.get("kind") in ("decision", "pending") and len(decisions_needed) < 6:
            decisions_needed.append(
                f"[{item.get('id')} {item.get('kind')}] {_clean_text(item.get('title'), max_len=100)}"
            )

    # 4. Suggested questions
    suggested_questions: list[str] = []
    if open_risks:
        suggested_questions.append(f"What is the owner and mitigation ETA for: {_cap_text(open_risks[0], 95)}?")
    if decisions_needed:
        suggested_questions.append(f"Can we finalize a decision today on: {_cap_text(decisions_needed[0], 95)}?")
    if clean_topic:
        suggested_questions.append(f"Are there uncaptured dependencies or blockers related to '{_cap_text(clean_topic, 70)}'?")
    if not recent_progress:
        suggested_questions.append(f"No recent task progress was recorded in the last {hours}h — which workstreams need status updates?")
    if clean_participants and len(suggested_questions) < 5:
        suggested_questions.append(
            f"Confirm action-item owners among {', '.join(clean_participants[:4])} before closing."
        )
    suggested_questions = suggested_questions[:5]

    # Headline strictly <= 200 characters.
    label = clean_title or clean_topic or "Sync"
    counts_part = (
        f"{len(recent_progress)} progress, {len(open_risks)} risk(s), {len(decisions_needed)} decision(s) ({hours}h)"
    )
    focus = ""
    if open_risks:
        focus = f"; top risk: {open_risks[0]}"
    elif decisions_needed:
        focus = f"; key decision: {decisions_needed[0]}"
    elif recent_progress:
        focus = f"; latest: {recent_progress[0]}"
    headline = _cap_text(f"{label}: {counts_part}{focus}", MAX_HEADLINE_CHARS)

    # Markdown brief
    md_lines: list[str] = [
        f"# Pre-Meeting Brief: {label}",
        f"> **TL;DR:** {headline}",
        "",
        f"- Lookback: `{hours}h` | Generated: `{ts_now.isoformat()}`",
    ]
    if clean_participants:
        md_lines.append(f"- Participants: {', '.join(clean_participants)}")
    if degraded_sources:
        md_lines.append(
            "- Degraded sources: " + ", ".join(f"`{d['source']}` ({d['reason']})" for d in degraded_sources)
        )

    def _append_section(heading: str, rows: list[str], empty_msg: str) -> None:
        md_lines.extend(["", f"## {heading}"])
        if rows:
            md_lines.extend(f"- {row}" for row in rows)
        else:
            md_lines.append(f"- {empty_msg}")

    _append_section("Recent Progress", recent_progress, "No recent progress recorded in this window.")
    _append_section("Open Risks", open_risks, "No open risks detected.")
    _append_section("Decisions Needed", decisions_needed, "No pending decisions or gates.")
    _append_section("Suggested Questions", suggested_questions, "Confirm next milestones and owners.")

    return {
        "generated_at": ts_now.isoformat(),
        "title": clean_title,
        "topic": clean_topic,
        "manager_id": mgr_filter,
        "project_id": proj_filter,
        "participants": clean_participants,
        "lookback_hours": hours,
        "headline": headline,
        "recent_progress": recent_progress,
        "open_risks": open_risks,
        "decisions_needed": decisions_needed,
        "suggested_questions": suggested_questions,
        "correlated_counts": {
            "tasks": len(tasks_all),
            "watches": len(watches_all),
            "incidents": len(incidents_all),
            "ledger_items": len(ledger_all),
        },
        "partial": bool(degraded_sources),
        "degraded_sources": degraded_sources,
        "markdown": "\n".join(md_lines),
    }
