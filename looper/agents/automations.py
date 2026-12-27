"""Event-driven Automation engine with zero-token ``--precheck`` gating,
subject-key coalescing, and one-shot deadline wakeup (Migration 2850).

Default-off guard: when ``system_settings['automations.enabled']`` is not true,
background sweeping is a no-op and existing schedule/watch behavior is unchanged.
Never uses ``asyncio.wait_for`` (uses ``asyncio.timeout`` everywhere).
Zero model calls are introduced here (RFC 0001).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..db import automations as db_automations
from ..db import system_settings as db_settings
from . import cron as cron_util
from . import schedule_gate

logger = logging.getLogger(__name__)

ENABLED_KEY = "automations.enabled"
SWEEP_INTERVAL_SECONDS = 30.0
DELIVERY_TIMEOUT_SECONDS = 60.0

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_.-]+)\}")
_TRUTHY = frozenset({"1", "true", "yes", "on"})

PrecheckRunner = Callable[
    [str, str, float],
    Awaitable[schedule_gate.GateResult],
]
DeliverCallback = Callable[
    [Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], str],
    Awaitable[str | Mapping[str, Any] | None],
]
WorkItemWaker = Callable[[str, str, Mapping[str, Any]], Awaitable[bool]]


class AutomationError(ValueError):
    """Typed error for automation validation and execution boundaries."""

    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def is_enabled_value(raw: str | None) -> bool:
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in _TRUTHY


async def is_enabled(*, pool=None) -> bool:
    """Return True only when ``system_settings['automations.enabled']`` is truthy."""
    stored = await db_settings.get_settings([ENABLED_KEY], pool=pool)
    return is_enabled_value(stored.get(ENABLED_KEY))


def _lookup_path(payload: Mapping[str, Any], path: str) -> Any:
    current: Any = payload
    for part in path.split("."):
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return None
    return current


def render_subject_key(template: str, event_payload: Mapping[str, Any] | None = None) -> str:
    """Render ``subject_key_template`` against ``event_payload`` and normalize to <= 200 chars."""
    if not template:
        return ""
    payload = event_payload or {}

    def _replace(match: re.Match[str]) -> str:
        val = _lookup_path(payload, match.group(1))
        return "" if val is None else str(val)

    rendered = _PLACEHOLDER_RE.sub(_replace, template)
    return db_automations.normalize_subject_key(rendered)


def matches_event_filter(
    event_filter: Mapping[str, Any] | None,
    event_payload: Mapping[str, Any] | None,
) -> bool:
    """Deterministic filter matching supporting exact values and list membership."""
    if not event_filter:
        return True
    payload = event_payload or {}
    for key, expected in event_filter.items():
        actual = _lookup_path(payload, key)
        if isinstance(expected, list):
            if actual not in expected:
                return False
        elif actual != expected:
            return False
    return True


def compute_next_fire_at(
    cron_expr: str | None,
    timezone_name: str = "UTC",
    *,
    after: datetime | None = None,
) -> datetime | None:
    """Validate and compute the next fire timestamp for a 5-field cron expression."""
    if not cron_expr or not cron_expr.strip():
        return None
    rule = cron_util.parse(cron_expr)
    try:
        tz = ZoneInfo(timezone_name or "UTC")
    except Exception as exc:
        raise AutomationError(f"invalid timezone {timezone_name!r}: {exc}") from None
    moment = after or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return cron_util.next_fire(rule, tz, moment)


def _resolve_precheck_work_dir_sync(
    raw_dir: str,
    project_root: str | None = None,
) -> str:
    """Resolve and confine ``precheck_work_dir`` without blocking the event loop directly."""
    cleaned = (raw_dir or "").strip()
    if project_root:
        root_path = Path(project_root).resolve()
        if not cleaned:
            return str(root_path)
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = root_path / candidate
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root_path)
        except ValueError:
            raise AutomationError(
                f"precheck_work_dir {raw_dir!r} escapes project workspace boundary",
                code="invalid",
            ) from None
        if not resolved.is_dir():
            raise AutomationError(
                f"precheck_work_dir {raw_dir!r} does not exist inside project workspace",
                code="invalid",
            )
        return str(resolved)

    if not cleaned:
        return os.getcwd()
    if ".." in Path(cleaned).parts:
        raise AutomationError(
            f"precheck_work_dir {raw_dir!r} must not contain path traversal segments",
            code="invalid",
        )
    resolved = Path(cleaned).resolve()
    if not resolved.is_dir():
        raise AutomationError(
            f"precheck_work_dir {raw_dir!r} does not exist",
            code="invalid",
        )
    return str(resolved)


async def run_precheck(
    automation: Mapping[str, Any],
    *,
    subject_key: str = "",
    trigger_reason: str = "event",
    project_root: str | None = None,
    runner: Callable[..., Awaitable[schedule_gate.GateResult]] | None = None,
) -> schedule_gate.GateResult:
    """Run ``precheck_command`` under the controlled ``schedule_gate`` runner.

    Injects only ``LOOPER_AUTOMATION_ID``, ``LOOPER_SUBJECT_KEY``, and
    ``LOOPER_TRIGGER_REASON`` on top of ``child_env.inherited()``.
    """
    command = (automation.get("precheck_command") or "").strip()
    if not command:
        return schedule_gate.GateResult(exit_code=0, stdout="", stderr_tail="")

    work_dir = await asyncio.to_thread(
        _resolve_precheck_work_dir_sync,
        str(automation.get("precheck_work_dir") or ""),
        project_root,
    )
    timeout_sec = float(automation.get("precheck_timeout_sec") or 30)
    aid = str(automation.get("automation_id") or "")
    env = {
        "LOOPER_AUTOMATION_ID": aid,
        "LOOPER_SUBJECT_KEY": subject_key,
        "LOOPER_TRIGGER_REASON": trigger_reason,
    }
    if runner is not None:
        return await runner(command, work_dir, timeout_sec, label=f"automation:{aid}", env=env)
    return await schedule_gate.run_gate(
        command,
        work_dir,
        timeout_sec,
        label=f"automation:{aid}",
        env=env,
    )


async def _default_wake_work_item(
    work_item_id: str,
    reason: str,
    context: Mapping[str, Any],
) -> bool:
    """Loosely coupled optional hook into Track A work_items (never hard-imports missing modules)."""
    try:
        from . import work_items as work_items_service  # type: ignore[import-not-found]
    except Exception:
        logger.debug("automations: Track A work_items module unavailable; skipping wakeup for %s", work_item_id)
        return False
    wake_fn = getattr(work_items_service, "wake_waiting_item", None)
    if not callable(wake_fn):
        return False
    try:
        await wake_fn(work_item_id, reason=reason, context=dict(context))
        return True
    except Exception:
        logger.warning("automations: failed to wake work_item %s", work_item_id, exc_info=True)
        return False


class AutomationEngine:
    """Unified event, cron, and one-shot automation executor and background sweeper."""

    def __init__(
        self,
        *,
        pool=None,
        broadcaster: Any = None,
        deliver_callback: DeliverCallback | None = None,
        precheck_runner: Callable[..., Awaitable[schedule_gate.GateResult]] | None = None,
        work_item_waker: WorkItemWaker | None = None,
        project_root_resolver: Callable[[str], Awaitable[str | None]] | None = None,
        sweep_interval_seconds: float = SWEEP_INTERVAL_SECONDS,
    ) -> None:
        self._pool = pool
        self._broadcaster = broadcaster
        self._deliver_callback = deliver_callback
        self._precheck_runner = precheck_runner
        self._work_item_waker = work_item_waker or _default_wake_work_item
        self._project_root_resolver = project_root_resolver
        self._sweep_interval = max(1.0, float(sweep_interval_seconds))
        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()

    def publish_run_updated(self, run: Mapping[str, Any]) -> None:
        if self._broadcaster is None:
            return
        payload = {
            "automation_id": str(run.get("automation_id") or ""),
            "run_id": str(run.get("run_id") or ""),
            "status": str(run.get("status") or ""),
            "subject_key": str(run.get("subject_key") or ""),
            "folded_count": int(run.get("folded_count", 0)),
        }
        publish_topic = getattr(self._broadcaster, "publish_topic", None)
        if callable(publish_topic):
            with contextlib.suppress(Exception):
                publish_topic("automation.run_updated", payload)

    async def _resolve_project_root(self, project_id: str | None) -> str | None:
        if not project_id or self._project_root_resolver is None:
            return None
        return await self._project_root_resolver(project_id)

    async def execute_automation(
        self,
        automation: Mapping[str, Any],
        *,
        trigger_reason: str = "event",
        subject_key: str | None = None,
        event_payload: Mapping[str, Any] | None = None,
        skip_precheck: bool = False,
        _allow_refire: bool = True,
        _once_already_claimed: bool = False,
    ) -> dict[str, Any]:
        """Execute one automation trigger with precheck gating, subject folding, and once semantics."""
        aid = str(automation["automation_id"])
        payload = dict(event_payload or {})
        resolved_subject = db_automations.normalize_subject_key(
            subject_key
            if subject_key is not None
            else (
                render_subject_key(str(automation.get("subject_key_template") or ""), payload)
                or str(automation.get("entity_ref") or "")
            )
        )

        # Start or fold at DB level to guarantee <= 1 active run per (automation_id, subject_key).
        run, folded = await db_automations.start_or_fold_run(
            automation_id=aid,
            subject_key=resolved_subject,
            trigger_reason=trigger_reason,
            event_payload=payload,
            pool=self._pool,
        )
        if folded:
            self.publish_run_updated(run)
            return {"run": run, "folded": True, "skipped": False}

        run_id = run["run_id"]
        precheck_stdout = ""
        precheck_stderr = ""
        precheck_exit_code: int | None = None

        # Zero-token --precheck gate (bypassed only when skip_precheck=True).
        if automation.get("precheck_command") and not skip_precheck:
            try:
                project_root = await self._resolve_project_root(automation.get("project_id"))
                gate = await run_precheck(
                    automation,
                    subject_key=resolved_subject,
                    trigger_reason=trigger_reason,
                    project_root=project_root,
                    runner=self._precheck_runner,
                )
            except AutomationError as exc:
                finished = await db_automations.finish_run(
                    run_id,
                    status="skipped_precheck",
                    llm_tokens_used=0,
                    error=str(exc),
                    pool=self._pool,
                )
                assert finished is not None
                self.publish_run_updated(finished)
                return {"run": finished, "folded": False, "skipped": True}

            precheck_exit_code = gate.exit_code
            precheck_stdout = gate.stdout
            precheck_stderr = gate.stderr_tail
            if not gate.ok:
                timeout_sec = float(automation.get("precheck_timeout_sec") or 30)
                finished = await db_automations.finish_run(
                    run_id,
                    status="skipped_precheck",
                    precheck_exit_code=gate.exit_code,
                    precheck_stdout_tail=gate.stdout,
                    precheck_stderr_tail=gate.stderr_tail,
                    llm_tokens_used=0,
                    error=gate.failure(timeout_sec),
                    pool=self._pool,
                )
                assert finished is not None
                self.publish_run_updated(finished)
                return {"run": finished, "folded": False, "skipped": True}

        # Enforce once=true atomicity before delivery.
        if automation.get("once") and not _once_already_claimed:
            claimed = await db_automations.mark_once_fired(aid, pool=self._pool)
            if claimed is None:
                finished = await db_automations.finish_run(
                    run_id,
                    status="folded",
                    precheck_exit_code=precheck_exit_code,
                    precheck_stdout_tail=precheck_stdout,
                    precheck_stderr_tail=precheck_stderr,
                    llm_tokens_used=0,
                    error="once automation already fired",
                    pool=self._pool,
                )
                assert finished is not None
                self.publish_run_updated(finished)
                return {"run": finished, "folded": True, "skipped": False}

        # Deliver to target handler / session.
        target_ref = ""
        llm_tokens_used = 0
        final_status = "timed_out" if trigger_reason == "deadline" else "succeeded"
        error_text = ""

        try:
            if self._deliver_callback is not None:
                async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
                    delivery_res = await self._deliver_callback(
                        automation,
                        run,
                        payload,
                        precheck_stdout,
                    )
                if isinstance(delivery_res, Mapping):
                    target_ref = str(delivery_res.get("target_ref") or "")
                    llm_tokens_used = max(0, int(delivery_res.get("llm_tokens_used", 0)))
                    if delivery_res.get("status") in db_automations.VALID_RUN_STATUSES:
                        final_status = str(delivery_res["status"])
                    if delivery_res.get("error"):
                        error_text = str(delivery_res["error"])
                elif isinstance(delivery_res, str):
                    target_ref = delivery_res
            else:
                if automation.get("origin_dispatch_id"):
                    target_ref = f"dispatch:{automation['origin_dispatch_id']}"
                elif automation.get("target_session_key"):
                    target_ref = f"session:{automation['target_session_key']}"
                elif automation.get("work_item_id"):
                    target_ref = f"work_item:{automation['work_item_id']}"
        except TimeoutError:
            final_status = "timed_out"
            error_text = f"automation delivery timed out after {DELIVERY_TIMEOUT_SECONDS:g}s"
        except Exception as exc:
            final_status = "failed"
            error_text = str(exc)

        finished = await db_automations.finish_run(
            run_id,
            status=final_status,
            precheck_exit_code=precheck_exit_code,
            precheck_stdout_tail=precheck_stdout,
            precheck_stderr_tail=precheck_stderr,
            llm_tokens_used=llm_tokens_used,
            target_ref=target_ref,
            error=error_text,
            pool=self._pool,
        )
        assert finished is not None
        await db_automations.update_automation(
            aid,
            last_fired_at=datetime.now(timezone.utc),
            pool=self._pool,
        )
        self.publish_run_updated(finished)

        # Wake optional linked Work Item on once/deadline fire.
        work_item_id = automation.get("work_item_id")
        if work_item_id and (automation.get("once") or trigger_reason == "deadline"):
            with contextlib.suppress(Exception):
                await self._work_item_waker(
                    str(work_item_id),
                    trigger_reason,
                    {
                        "automation_id": aid,
                        "run_id": run_id,
                        "subject_key": resolved_subject,
                        "status": final_status,
                    },
                )

        # Single bounded catch-up run if concurrent events were folded into this run.
        refired_run = None
        if (
            _allow_refire
            and finished["folded_count"] > 0
            and not automation.get("once")
            and final_status in ("succeeded", "failed")
        ):
            refire_res = await self.execute_automation(
                automation,
                trigger_reason="folded_catchup",
                subject_key=resolved_subject,
                event_payload={"folded_events": finished["folded_events"]},
                skip_precheck=skip_precheck,
                _allow_refire=False,
            )
            refired_run = refire_res["run"]

        return {
            "run": finished,
            "folded": False,
            "skipped": False,
            "refired_run": refired_run,
        }

    async def run_now(
        self,
        automation_id: str,
        *,
        subject_key: str | None = None,
        event_payload: Mapping[str, Any] | None = None,
        skip_precheck: bool = True,
    ) -> dict[str, Any]:
        """Manually trigger an automation immediately (bypasses precheck by default)."""
        automation = await db_automations.get_automation(automation_id, pool=self._pool)
        if automation is None:
            raise AutomationError(f"automation not found: {automation_id!r}", code="not_found")
        return await self.execute_automation(
            automation,
            trigger_reason="manual",
            subject_key=subject_key,
            event_payload=event_payload,
            skip_precheck=skip_precheck,
        )

    async def dispatch_event(
        self,
        *,
        event_source: str,
        event_payload: Mapping[str, Any],
        subject_key: str | None = None,
        manager_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fan out an inbound event to all matching enabled automations."""
        if not await is_enabled(pool=self._pool):
            return []
        candidates = await db_automations.list_automations(
            enabled=True,
            manager_id=manager_id,
            event_source=event_source,
            pool=self._pool,
        )
        results: list[dict[str, Any]] = []
        for automation in candidates:
            if not matches_event_filter(automation.get("event_filter"), event_payload):
                continue
            outcome = await self.execute_automation(
                automation,
                trigger_reason="event",
                subject_key=subject_key,
                event_payload=event_payload,
                skip_precheck=False,
            )
            results.append(outcome)
        return results

    async def sweep_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Run one sweep for due ``once`` deadlines and due ``cron`` automations.

        No-op when ``automations.enabled`` is false.
        """
        if not await is_enabled(pool=self._pool):
            return {"enabled": False, "cron_fired": 0, "once_deadlines_fired": 0}

        ts = now or datetime.now(timezone.utc)
        once_fired = 0
        cron_fired = 0

        due_once = await db_automations.claim_due_once_deadlines(now=ts, pool=self._pool)
        for automation in due_once:
            await self.execute_automation(
                automation,
                trigger_reason="deadline",
                event_payload={"deadline_at": automation.get("deadline_at")},
                skip_precheck=True,
                _once_already_claimed=True,
            )
            once_fired += 1

        due_cron = await db_automations.list_due_cron_automations(now=ts, pool=self._pool)
        for automation in due_cron:
            next_fire = compute_next_fire_at(
                automation.get("cron"),
                str(automation.get("timezone") or "UTC"),
                after=ts,
            )
            await db_automations.update_automation(
                automation["automation_id"],
                next_fire_at=next_fire,
                pool=self._pool,
            )
            await self.execute_automation(
                automation,
                trigger_reason="cron",
                event_payload={"scheduled_at": ts.isoformat()},
                skip_precheck=False,
            )
            cron_fired += 1

        return {
            "enabled": True,
            "cron_fired": cron_fired,
            "once_deadlines_fired": once_fired,
        }

    async def _loop(self) -> None:
        while not self._stopped.is_set():
            try:
                async with asyncio.timeout(self._sweep_interval):
                    await self._stopped.wait()
                break
            except TimeoutError:
                pass
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("automations: background sweep failed", exc_info=True)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._loop(), name="automation-engine")

    async def stop(self) -> None:
        self._stopped.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
