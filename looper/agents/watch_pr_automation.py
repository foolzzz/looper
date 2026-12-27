"""Out-of-the-box ``watch-pr / watch-mr`` orchestration built on Automations (Migration 2850).

Capabilities:
- Listens for CI failures, CI passes, merge conflicts, and review comments;
- Routes remediation instructions back to the **original Live Worker** via
  ``LiveWorkerPool.send_to_worker`` (avoiding cold repository re-reads), falling
  back to the bound Manager session only when the original worker is gone;
- Enforces a strict ``max_fix_attempts = 2`` circuit breaker: past the budget,
  stops auto-remediation, transitions the linked ``entity_watches`` record to
  ``circuit_broken``, emits ``automation.run_updated``, and optionally notifies
  Track A ``work_items`` via a loosely coupled hook;
- Enforces code-level sender allowlisting (``who_can_ask`` / ``owner_gate``):
  unauthorized external comments never trigger code edits and are recorded as
  ``denied_sender`` with ``[UNTRUSTED PR COMMENT]`` fencing.

Never uses ``asyncio.wait_for`` (uses ``asyncio.timeout`` everywhere).
Zero model calls are introduced here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..db import automations as db_automations
from ..db import digital_employee_autonomy as db_autonomy
from . import entity_watch, entity_watch_poller
from .automations import AutomationError

logger = logging.getLogger(__name__)

DEFAULT_MAX_FIX_ATTEMPTS = 2
WATCH_PR_EVENT_KINDS: frozenset[str] = frozenset({
    "ci_failed",
    "ci_passed",
    "merge_conflict",
    "review_requested_changes",
})
_UNTRUSTED_OPEN = "[UNTRUSTED PR COMMENT]"
_UNTRUSTED_CLOSE = "[/UNTRUSTED PR COMMENT]"
_SEND_TIMEOUT_SECONDS = 30.0

CircuitBreakNotifier = Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[dict[str, Any] | None]]
MergeGateEvaluator = Callable[[Mapping[str, Any], Mapping[str, Any]], Awaitable[dict[str, Any]]]
ManagerFallbackCallback = Callable[[Mapping[str, Any], str], Awaitable[str | None]]


@dataclass(frozen=True)
class WatchPREvent:
    """Normalized PR/MR event consumed by ``WatchPRAutomationOrchestrator``."""

    event_kind: str
    entity_ref: str
    author: str = ""
    is_bot: bool = False
    repo_owner: str = ""
    pr_author: str = ""
    failing_checks: tuple[str, ...] = ()
    comment_body: str = ""
    comment_id: str = ""
    head_sha: str = ""
    merge_state_status: str = ""
    open_review_threads: int = 0
    executed_ci_jobs_count: int = 0
    raw_payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.event_kind not in WATCH_PR_EVENT_KINDS:
            allowed = ", ".join(sorted(WATCH_PR_EVENT_KINDS))
            raise AutomationError(
                f"unsupported watch_pr event_kind {self.event_kind!r}; expected one of: {allowed}"
            )


def _norm_actor(name: str | None) -> str:
    return (name or "").strip().lower().lstrip("@")


def _extract_repo_owner(entity_ref: str | None) -> str:
    if not entity_ref:
        return ""
    parsed = entity_watch_poller.parse_github_pr_ref(entity_ref)
    if parsed is None:
        return ""
    repo, _ = parsed
    owner, _, _ = repo.partition("/")
    return _norm_actor(owner)


def normalize_pr_entity_ref(entity_ref: str) -> str:
    """Normalize ``owner/repo#123`` or a GitHub PR URL to ``owner/repo#123``."""
    parsed = entity_watch_poller.parse_github_pr_ref(entity_ref)
    if parsed is None:
        raise AutomationError(
            f"invalid PR entity_ref {entity_ref!r}; expected 'owner/repo#123' or GitHub PR URL"
        )
    repo, number = parsed
    return f"{repo}#{number}"


def wrap_untrusted_pr_comment(author: str, body: str, *, max_chars: int = 1500) -> str:
    """Fence untrusted external PR comments to guard against prompt injection."""
    safe_author = (author or "unknown").replace("[", "(").replace("]", ")")
    cleaned = (body or "").replace(_UNTRUSTED_OPEN, "[untrusted-open]").replace(
        _UNTRUSTED_CLOSE, "[untrusted-close]"
    )
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "...(truncated)"
    return f"{_UNTRUSTED_OPEN} author={safe_author}\n{cleaned}\n{_UNTRUSTED_CLOSE}"


def check_pr_sender_allowed(
    author: str,
    automation: Mapping[str, Any],
    *,
    is_bot: bool = False,
    repo_owner: str = "",
    pr_author: str = "",
    bot_allowlist: Sequence[str] = (),
) -> tuple[bool, str]:
    """Enforce ``who_can_ask`` / ``owner_gate`` sender allowlist in code.

    Returns ``(allowed, reason)``.
    """
    if not bool(automation.get("owner_gate", True)):
        return True, "owner_gate_disabled"

    actor = _norm_actor(author)
    if not actor:
        return False, "empty_sender"

    who_can_ask = {_norm_actor(item) for item in (automation.get("who_can_ask") or ()) if _norm_actor(item)}
    if actor in who_can_ask:
        return True, "in_who_can_ask"

    meta = automation.get("metadata") if isinstance(automation.get("metadata"), Mapping) else {}
    effective_owner = _norm_actor(repo_owner) or _norm_actor(meta.get("repo_owner")) or _extract_repo_owner(
        automation.get("entity_ref")
    )
    if effective_owner and actor == effective_owner:
        return True, "repo_owner"

    effective_pr_author = _norm_actor(pr_author) or _norm_actor(meta.get("pr_author"))
    if effective_pr_author and actor == effective_pr_author:
        return True, "pr_author"

    if is_bot:
        meta_bots = meta.get("bot_allowlist") if isinstance(meta.get("bot_allowlist"), Sequence) else ()
        allowed_bots = {_norm_actor(b) for b in (*bot_allowlist, *meta_bots) if _norm_actor(b)}
        if actor in allowed_bots:
            return True, "allowlisted_bot"

    return False, "sender_not_allowed"


async def register_watch_pr(
    *,
    entity_ref: str,
    manager_id: str = "manager",
    project_id: str | None = None,
    name: str | None = None,
    origin_dispatch_id: str | None = None,
    task_id: str | None = None,
    target_session_key: str | None = None,
    work_item_id: str | None = None,
    max_fix_attempts: int = DEFAULT_MAX_FIX_ATTEMPTS,
    who_can_ask: Sequence[str] | None = None,
    owner_gate: bool = True,
    pr_author: str | None = None,
    bot_allowlist: Sequence[str] | None = None,
    precheck_command: str | None = None,
    precheck_timeout_sec: int = 30,
    precheck_work_dir: str = "",
    pool=None,
) -> dict[str, Any]:
    """Idempotently register a ``watch_pr`` automation and its companion ``entity_watches`` row."""
    canonical_ref = normalize_pr_entity_ref(entity_ref)
    mgr = (manager_id or "manager").strip() or "manager"
    meta: dict[str, Any] = {}
    if task_id:
        meta["task_id"] = task_id.strip()
    if pr_author:
        meta["pr_author"] = pr_author.strip().lstrip("@")
    if bot_allowlist:
        meta["bot_allowlist"] = [str(b).strip().lstrip("@") for b in bot_allowlist if str(b).strip()]

    existing = await db_automations.get_active_watch_pr(mgr, canonical_ref, pool=pool)
    if existing is not None:
        merged_meta = {**existing.get("metadata", {}), **meta}
        updated = await db_automations.update_automation(
            existing["automation_id"],
            project_id=project_id if project_id is not None else existing.get("project_id"),
            origin_dispatch_id=(
                origin_dispatch_id if origin_dispatch_id is not None else existing.get("origin_dispatch_id")
            ),
            target_session_key=(
                target_session_key if target_session_key is not None else existing.get("target_session_key")
            ),
            work_item_id=work_item_id if work_item_id is not None else existing.get("work_item_id"),
            max_fix_attempts=max_fix_attempts,
            who_can_ask=who_can_ask if who_can_ask is not None else existing.get("who_can_ask", []),
            owner_gate=owner_gate,
            precheck_command=precheck_command if precheck_command is not None else existing.get("precheck_command"),
            precheck_timeout_sec=precheck_timeout_sec,
            precheck_work_dir=precheck_work_dir or existing.get("precheck_work_dir", ""),
            metadata=merged_meta,
            pool=pool,
        )
        automation = updated or existing
        created = False
    else:
        automation = await db_automations.create_automation(
            name=(name or f"watch-pr {canonical_ref}")[:160],
            kind="watch_pr",
            enabled=True,
            manager_id=mgr,
            project_id=project_id,
            event_source="entity_watch",
            event_filter={"entity_ref": canonical_ref},
            precheck_command=precheck_command,
            precheck_timeout_sec=precheck_timeout_sec,
            precheck_work_dir=precheck_work_dir,
            subject_key_template="pr:{entity_ref}",
            once=False,
            target_session_key=target_session_key,
            origin_dispatch_id=origin_dispatch_id,
            work_item_id=work_item_id,
            entity_ref=canonical_ref,
            max_fix_attempts=max_fix_attempts,
            who_can_ask=who_can_ask,
            owner_gate=owner_gate,
            metadata=meta,
            pool=pool,
        )
        created = True

    watch_row = await db_autonomy.upsert_watch(
        manager_id=mgr,
        entity_kind="github_pr",
        entity_ref=canonical_ref,
        state=entity_watch.WatchState.WATCHING.value,
        max_attempts=max_fix_attempts,
        bot_allowlist=list(bot_allowlist or ()),
        metadata={"automation_id": automation["automation_id"], **meta},
        pool=pool,
    )
    return {"automation": automation, "watch": watch_row, "created": created}


async def _default_circuit_break_notify(
    automation: Mapping[str, Any],
    context: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Loosely coupled optional Track A hook: create a human-readable Needs You work item if available."""
    try:
        from . import work_items as work_items_service  # type: ignore[import-not-found]
    except Exception:
        logger.debug("watch_pr: Track A work_items module unavailable; emitting event only")
        return None
    upsert_fn = getattr(work_items_service, "upsert_from_source", None)
    if not callable(upsert_fn):
        return None
    entity_ref = str(automation.get("entity_ref") or "")
    max_fix = int(automation.get("max_fix_attempts") or DEFAULT_MAX_FIX_ATTEMPTS)
    asks = [
        {
            "id": "q1",
            "question": f"自动修复已尝试 {max_fix} 次仍未通过，希望怎么处理？",
            "options": [
                {"key": "retry", "label": "继续让原工程师排查", "description": "额外增加 1 次修复预算"},
                {"key": "takeover", "label": "我来手动接管", "description": "暂停自动监控并保留分支"},
                {"key": "close", "label": "暂不合并，先搁置", "description": "标记本事项为已取消"},
            ],
            "recommended_index": 0,
            "multi_select": False,
            "allow_free_text": True,
        }
    ]
    try:
        return await upsert_fn(
            source_kind="watch_pr",
            source_ref=str(automation["automation_id"]),
            title=f"PR 自动修复触发熔断：{entity_ref}"[:200],
            summary=str(context.get("summary") or ""),
            status="needs_you",
            manager_id=str(automation.get("manager_id") or "manager"),
            project_id=automation.get("project_id"),
            session_key=automation.get("target_session_key"),
            worker_dispatch_id=automation.get("origin_dispatch_id"),
            asks=asks,
        )
    except Exception:
        logger.warning("watch_pr: optional Track A escalation failed", exc_info=True)
        return None


async def _default_evaluate_merge_gate(
    automation: Mapping[str, Any],
    event_context: Mapping[str, Any],
) -> dict[str, Any]:
    """Loosely coupled optional Track C hook: default safely to ``needs_you`` when unavailable."""
    try:
        from . import contract_gates  # type: ignore[import-not-found]
    except Exception:
        return {
            "gate_decision": "needs_you",
            "gate_reasons": ["contract_gates_unavailable_default_confirm"],
        }
    eval_fn = getattr(contract_gates, "evaluate_merge_gate_for_pr", None)
    if not callable(eval_fn):
        return {
            "gate_decision": "needs_you",
            "gate_reasons": ["repo_policy_confirm_each"],
        }
    try:
        return await eval_fn(automation=automation, event=event_context)
    except Exception:
        logger.warning("watch_pr: optional Track C merge gate evaluation failed", exc_info=True)
        return {
            "gate_decision": "needs_you",
            "gate_reasons": ["contract_gate_evaluation_error"],
        }


def _build_remediation_message(
    automation: Mapping[str, Any],
    event: WatchPREvent,
    *,
    attempt_no: int,
    max_attempts: int,
) -> str:
    lines = [
        f"[watch-pr] {event.entity_ref} ({event.event_kind}) — attempt {attempt_no}/{max_attempts}",
    ]
    if event.head_sha:
        lines.append(f"Head SHA: {event.head_sha}")
    if event.event_kind == "ci_failed":
        checks = ", ".join(event.failing_checks) if event.failing_checks else "(unspecified check)"
        lines.append(f"Failing CI checks: {checks}")
        lines.append("Please inspect the failing checks, apply the minimal fix on this branch, verify tests, and push.")
    elif event.event_kind == "merge_conflict":
        lines.append(f"Merge state: {event.merge_state_status or 'CONFLICTING'}")
        lines.append("Please rebase/merge the latest base branch, resolve conflicts cleanly, re-run tests, and push.")
    elif event.event_kind == "review_requested_changes":
        lines.append(f"Review feedback from authorized sender @{event.author}:")
        lines.append(wrap_untrusted_pr_comment(event.author, event.comment_body))
        lines.append("Please evaluate the review comment on the current branch, apply fixes if valid, verify tests, and push.")
    return "\n".join(lines)


class WatchPRAutomationOrchestrator:
    """Executes the ``watch-pr / watch-mr`` closed loop for a PR event."""

    def __init__(
        self,
        *,
        pool=None,
        live_workers: Any = None,
        broadcaster: Any = None,
        manager_fallback: ManagerFallbackCallback | None = None,
        circuit_break_notifier: CircuitBreakNotifier | None = None,
        merge_gate_evaluator: MergeGateEvaluator | None = None,
    ) -> None:
        self._pool = pool
        self._live_workers = live_workers
        self._broadcaster = broadcaster
        self._manager_fallback = manager_fallback
        self._circuit_break_notifier = circuit_break_notifier or _default_circuit_break_notify
        self._merge_gate_evaluator = merge_gate_evaluator or _default_evaluate_merge_gate

    def _publish_run_updated(self, run: Mapping[str, Any], *, extra: Mapping[str, Any] | None = None) -> None:
        if self._broadcaster is None:
            return
        payload: dict[str, Any] = {
            "automation_id": str(run.get("automation_id") or ""),
            "run_id": str(run.get("run_id") or ""),
            "status": str(run.get("status") or ""),
            "subject_key": str(run.get("subject_key") or ""),
        }
        if extra:
            payload.update(extra)
        publish_topic = getattr(self._broadcaster, "publish_topic", None)
        if callable(publish_topic):
            with contextlib.suppress(Exception):
                publish_topic("automation.run_updated", payload)

    async def _route_to_origin_worker_or_fallback(
        self,
        automation: Mapping[str, Any],
        instruction: str,
    ) -> tuple[str, str]:
        """Try ``LiveWorkerPool.send_to_worker`` first; fall back to Manager only if worker is gone."""
        origin_dispatch_id = (automation.get("origin_dispatch_id") or "").strip()
        meta = automation.get("metadata") if isinstance(automation.get("metadata"), Mapping) else {}
        task_id = str(meta.get("task_id") or "")

        if origin_dispatch_id and self._live_workers is not None:
            send_fn = getattr(self._live_workers, "send_to_worker", None)
            if callable(send_fn):
                try:
                    async with asyncio.timeout(_SEND_TIMEOUT_SECONDS):
                        await send_fn(
                            task_id=task_id,
                            to=origin_dispatch_id,
                            body=instruction,
                            kind="instruct",
                            delivery="steer",
                        )
                    return "origin_worker", f"dispatch:{origin_dispatch_id}"
                except Exception as exc:
                    logger.info(
                        "watch_pr: origin worker %s unreachable (%s); falling back to manager session",
                        origin_dispatch_id,
                        exc,
                    )

        if self._manager_fallback is not None:
            async with asyncio.timeout(_SEND_TIMEOUT_SECONDS):
                fallback_ref = await self._manager_fallback(automation, instruction)
            return "manager_fallback", str(fallback_ref or f"session:{automation.get('target_session_key') or ''}")

        session_key = str(automation.get("target_session_key") or "")
        return "manager_fallback", f"session:{session_key}" if session_key else ""

    async def _mark_watch_circuit_broken(self, automation: Mapping[str, Any], reason: str) -> None:
        entity_ref = automation.get("entity_ref")
        if not entity_ref:
            return
        with contextlib.suppress(Exception):
            watches = await db_autonomy.list_watches(
                str(automation.get("manager_id") or "manager"),
                entity_kind="github_pr",
                pool=self._pool,
            )
            watch = next((w for w in watches if w.get("entity_ref") == str(entity_ref)), None)
            if watch is not None:
                await db_autonomy.upsert_watch(
                    manager_id=watch["manager_id"],
                    entity_kind=watch["entity_kind"],
                    entity_ref=watch["entity_ref"],
                    state=entity_watch.WatchState.CIRCUIT_BROKEN.value,
                    last_fingerprint=watch.get("last_fingerprint", ""),
                    attempt_count=int(automation.get("fix_attempts_used") or 0),
                    max_attempts=int(automation.get("max_fix_attempts") or DEFAULT_MAX_FIX_ATTEMPTS),
                    human_takeover=bool(watch.get("human_takeover", False)),
                    bot_allowlist=list(watch.get("bot_allowlist") or ()),
                    metadata={**dict(watch.get("metadata") or {}), "escalate_to_gate": True, "circuit_break_reason": reason},
                    pool=self._pool,
                )

    async def handle_event(
        self,
        automation: Mapping[str, Any],
        event: WatchPREvent,
    ) -> dict[str, Any]:
        """Process one PR event with sender gating, folding, worker routing, and circuit breaking."""
        aid = str(automation["automation_id"])
        entity_ref = normalize_pr_entity_ref(event.entity_ref)
        subject_key = f"pr:{entity_ref}"
        trigger_reason = f"watch_pr_{event.event_kind}"

        # 1. Code-level sender allowlist gate for review comments (never consumes fix budget).
        if event.event_kind == "review_requested_changes":
            allowed, sender_reason = check_pr_sender_allowed(
                event.author,
                automation,
                is_bot=event.is_bot,
                repo_owner=event.repo_owner,
                pr_author=event.pr_author,
            )
            if not allowed:
                fenced = wrap_untrusted_pr_comment(event.author, event.comment_body)
                run = await db_automations.record_terminal_run(
                    automation_id=aid,
                    status="denied_sender",
                    subject_key=subject_key,
                    trigger_reason=trigger_reason,
                    llm_tokens_used=0,
                    error=f"sender @{event.author or 'unknown'} denied ({sender_reason})",
                    pool=self._pool,
                )
                self._publish_run_updated(run, extra={"denied_sender": event.author, "reason": sender_reason})
                return {
                    "status": "denied_sender",
                    "allowed": False,
                    "reason": sender_reason,
                    "run": run,
                    "operator_summary": fenced,
                }

        # 2. Subject-key folding guard to prevent concurrent remediation runs on the same PR.
        run, folded = await db_automations.start_or_fold_run(
            automation_id=aid,
            subject_key=subject_key,
            trigger_reason=trigger_reason,
            event_payload={
                "event_kind": event.event_kind,
                "entity_ref": entity_ref,
                "author": event.author,
                "failing_checks": list(event.failing_checks),
                "head_sha": event.head_sha,
            },
            pool=self._pool,
        )
        if folded:
            self._publish_run_updated(run, extra={"folded": True})
            return {"status": "folded", "folded": True, "run": run}

        run_id = run["run_id"]

        # 3. CI passed path -> optional Track C merge gate evaluation.
        if event.event_kind == "ci_passed":
            if event.open_review_threads > 0:
                finished = await db_automations.finish_run(
                    run_id,
                    status="succeeded",
                    target_ref=f"pr:{entity_ref}",
                    error=f"waiting on {event.open_review_threads} unresolved review thread(s)",
                    pool=self._pool,
                )
                assert finished is not None
                self._publish_run_updated(finished)
                return {
                    "status": "waiting_review_threads",
                    "gate_decision": "blocked",
                    "run": finished,
                }
            gate_result = await self._merge_gate_evaluator(
                automation,
                {
                    "entity_ref": entity_ref,
                    "head_sha": event.head_sha,
                    "executed_ci_jobs_count": event.executed_ci_jobs_count,
                    "open_review_threads": event.open_review_threads,
                },
            )
            finished = await db_automations.finish_run(
                run_id,
                status="succeeded",
                target_ref=f"pr:{entity_ref}",
                pool=self._pool,
            )
            assert finished is not None
            self._publish_run_updated(finished, extra={"gate_decision": gate_result.get("gate_decision")})
            return {
                "status": "ci_passed",
                "gate_decision": gate_result.get("gate_decision", "needs_you"),
                "gate_reasons": gate_result.get("gate_reasons", []),
                "run": finished,
            }

        # 4. Remediation path (ci_failed / merge_conflict / authorized review_requested_changes).
        latest = await db_automations.get_automation(aid, pool=self._pool) or dict(automation)
        used = int(latest.get("fix_attempts_used") or 0)
        limit = int(latest.get("max_fix_attempts") or DEFAULT_MAX_FIX_ATTEMPTS)

        if used >= limit:
            reason = f"max_fix_attempts ({limit}) reached for {entity_ref}"
            finished = await db_automations.finish_run(
                run_id,
                status="circuit_broken",
                llm_tokens_used=0,
                target_ref=f"pr:{entity_ref}",
                error=reason,
                pool=self._pool,
            )
            assert finished is not None
            await self._mark_watch_circuit_broken(latest, reason)
            escalated = await self._circuit_break_notifier(
                latest,
                {
                    "reason": reason,
                    "event_kind": event.event_kind,
                    "entity_ref": entity_ref,
                    "summary": f"{entity_ref} ({event.event_kind}) 已达到自动修复上限 ({limit} 次)，需人工介入。",
                },
            )
            self._publish_run_updated(finished, extra={"circuit_broken": True, "entity_ref": entity_ref})
            return {
                "status": "circuit_broken",
                "circuit_broken": True,
                "fix_attempts_used": used,
                "max_fix_attempts": limit,
                "escalated_work_item": escalated,
                "run": finished,
            }

        # Consume 1 fix attempt and route back to original Live Worker (or fallback).
        updated_auto = await db_automations.increment_fix_attempts(aid, pool=self._pool) or latest
        attempt_no = int(updated_auto.get("fix_attempts_used") or (used + 1))
        instruction = _build_remediation_message(
            updated_auto,
            event,
            attempt_no=attempt_no,
            max_attempts=limit,
        )

        try:
            route_kind, target_ref = await self._route_to_origin_worker_or_fallback(updated_auto, instruction)
        except Exception as exc:
            finished = await db_automations.finish_run(
                run_id,
                status="failed",
                error=str(exc),
                pool=self._pool,
            )
            assert finished is not None
            self._publish_run_updated(finished)
            return {
                "status": "failed",
                "error": str(exc),
                "fix_attempts_used": attempt_no,
                "run": finished,
            }

        finished = await db_automations.finish_run(
            run_id,
            status="succeeded",
            target_ref=target_ref,
            pool=self._pool,
        )
        assert finished is not None
        self._publish_run_updated(finished, extra={"route": route_kind, "attempt": attempt_no})
        return {
            "status": "dispatched",
            "route": route_kind,
            "target_ref": target_ref,
            "fix_attempts_used": attempt_no,
            "max_fix_attempts": limit,
            "run": finished,
        }
