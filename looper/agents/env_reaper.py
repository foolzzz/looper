"""Write-ahead orphan instance reaper with exponential backoff and P1 incident escalation.

Guarantees zero silent remote instance leaks:
- Scans ``workspace_env_instances`` joined with ``workspace_env_instance_leases``
  and ``tasks`` on startup (``startup_reconcile``) and every 5 minutes
  (``lease_expired_orphan``).
- Retries failed reaps with exponential backoff up to ``MAX_REAP_ATTEMPTS = 5``.
- Appends every attempt to ``workspace_env_reap_audit``.
- Escalates to a P1 (``severity="critical"``) ``system_incidents`` record when
  an instance exhausts all 5 attempts so operators are immediately notified.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from ..db import credential_broker as db_broker
from ..db import execution_hosts as db_execution_hosts
from ..db import system_incidents as db_system_incidents
from . import credential_broker, env_provider

logger = logging.getLogger(__name__)

DEFAULT_REAP_INTERVAL_SECONDS = 300.0
MAX_REAP_ATTEMPTS = 5
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 3600

IncidentRecorder = Callable[..., Awaitable[Any]]


def backoff_seconds_for_attempt(reap_attempts: int) -> int:
    """Return exponential backoff delay in seconds before the next reap retry."""
    if reap_attempts <= 0:
        return 0
    return min(MAX_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * (2 ** (reap_attempts - 1)))


def _parse_iso(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_eligible_for_reap(
    candidate: Mapping[str, Any],
    *,
    now: datetime | None = None,
    force: bool = False,
) -> tuple[bool, str]:
    """Check whether an orphan candidate should be reaped now or deferred by backoff."""
    attempts = int(candidate.get("reap_attempts") or 0)
    if not force and attempts >= MAX_REAP_ATTEMPTS:
        return False, "max_attempts_exhausted"
    if force or attempts <= 0:
        return True, "ready"
    last_attempt = _parse_iso(candidate.get("last_reap_attempt_at"))
    if last_attempt is None:
        return True, "ready"
    current = now or datetime.now(timezone.utc)
    required = backoff_seconds_for_attempt(attempts)
    elapsed = (current - last_attempt).total_seconds()
    if elapsed < required:
        return False, f"backoff_wait_{int(required - elapsed)}s"
    return True, "ready"


async def reap_orphan_instances(
    *,
    host_id: str | None = None,
    stale_minutes: int | None = None,
    trigger_reason: str = "lease_expired_orphan",
    dry_run: bool = False,
    force: bool = False,
    limit: int = 100,
    pool=None,
    driver_override: env_provider.EnvironmentProviderDriver | None = None,
    incident_recorder: IncidentRecorder | None = None,
) -> dict[str, Any]:
    """Scan and reap orphaned workspace environment instances with audit logging."""
    if trigger_reason not in db_execution_hosts.VALID_REAP_REASONS:
        raise ValueError(f"unsupported trigger_reason: {trigger_reason!r}")

    candidates = await db_execution_hosts.list_orphan_candidates(
        host_id=host_id,
        stale_minutes=stale_minutes,
        limit=limit,
        pool=pool,
    )

    if dry_run:
        return {
            "dry_run": True,
            "scanned": len(candidates),
            "reaped": 0,
            "failed": 0,
            "skipped": 0,
            "escalated": 0,
            "candidates": [
                {
                    "instance_id": c["instance_id"],
                    "project_id": c["project_id"],
                    "host_id": c.get("host_id"),
                    "state": c["state"],
                    "reap_attempts": int(c.get("reap_attempts") or 0),
                }
                for c in candidates
            ],
            "results": [],
        }

    recorder = incident_recorder or db_system_incidents.record_or_bump_incident
    reaped = 0
    failed = 0
    skipped = 0
    escalated = 0
    results: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)

    for candidate in candidates:
        instance_id = candidate["instance_id"]
        cand_host_id = candidate.get("host_id")
        eligible, skip_reason = is_eligible_for_reap(candidate, now=now, force=force)
        if not eligible:
            skipped += 1
            results.append({
                "instance_id": instance_id,
                "host_id": cand_host_id,
                "outcome": "skipped",
                "reason": skip_reason,
            })
            continue

        # Increment reap attempt counter if lease exists.
        lease_after = await db_execution_hosts.record_reap_attempt(instance_id, pool=pool)
        attempts_now = (
            int(lease_after["reap_attempts"])
            if lease_after is not None
            else int(candidate.get("reap_attempts") or 0) + 1
        )

        # Revoke any Credential Broker session lease bound to this orphan instance so
        # a crashed or disconnected remote host can never retain an active ticket.
        broker_lease_id = candidate.get("broker_lease_id")
        if broker_lease_id:
            try:
                live_broker = credential_broker.get_global_broker()
                if live_broker is not None:
                    await live_broker.lease_store.revoke_lease(
                        str(broker_lease_id),
                        reason="orphan_instance_reaped",
                    )
                else:
                    await db_broker.revoke_lease(
                        str(broker_lease_id),
                        reason="orphan_instance_reaped",
                        pool=pool,
                    )
            except Exception:
                logger.warning(
                    "env_reaper failed to revoke broker lease %s for orphan %s",
                    broker_lease_id,
                    instance_id,
                    exc_info=True,
                )

        # Resolve host config for container/ssh/recipe drivers when host_id is set.
        override_cfg: dict[str, Any] | None = None
        if cand_host_id:
            host_row = await db_execution_hosts.get_host_by_id(cand_host_id, pool=pool)
            if host_row is not None:
                override_cfg = {
                    **(host_row.get("recipe_config_json") or {}),
                    "provider_kind": candidate["provider_kind"],
                    "ssh_host": host_row.get("ssh_host") or "",
                    "remote_workdir": host_row.get("remote_workdir") or "",
                    "container_image": host_row.get("container_image") or "",
                }

        started = time.monotonic()
        try:
            reap_res = await env_provider.reap_instance(
                instance_id,
                config=override_cfg,
                pool=pool,
                driver_override=driver_override,
            )
            ok = bool(reap_res.get("ok"))
            err_text = str(reap_res.get("error") or "")
            outcome = "destroyed" if ok else "failed"
        except env_provider.EnvInstanceNotFoundError:
            ok = True
            err_text = ""
            outcome = "already_gone"
        except Exception as exc:
            ok = False
            err_text = str(exc) or exc.__class__.__name__
            outcome = "failed"

        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        await db_execution_hosts.record_reap_audit(
            instance_id=instance_id,
            host_id=cand_host_id,
            trigger_reason=trigger_reason,
            outcome=outcome,
            duration_ms=duration_ms,
            error_summary=err_text,
            pool=pool,
        )

        if ok:
            reaped += 1
        else:
            failed += 1
            if attempts_now >= MAX_REAP_ATTEMPTS:
                escalated += 1
                try:
                    await recorder(
                        dedup_key=f"env_reaper:orphan:{instance_id}",
                        source="env_reaper",
                        component="remote_execution",
                        severity="critical",
                        summary=(
                            f"Orphan remote environment instance {instance_id} failed cleanup "
                            f"after {attempts_now} attempts"
                        ),
                        detail_json={
                            "instance_id": instance_id,
                            "host_id": cand_host_id,
                            "project_id": candidate["project_id"],
                            "attempts": attempts_now,
                            "error": err_text[:500],
                        },
                        remediation=f"Inspect remote host and manually destroy instance {instance_id}, then run `looper env reap`.",
                        pool=pool,
                    )
                except Exception:
                    logger.warning("env_reaper failed to record P1 incident for %s", instance_id, exc_info=True)

        results.append({
            "instance_id": instance_id,
            "host_id": cand_host_id,
            "outcome": outcome,
            "attempts": attempts_now,
            "duration_ms": duration_ms,
            "error": err_text,
        })

    return {
        "dry_run": False,
        "scanned": len(candidates),
        "reaped": reaped,
        "failed": failed,
        "skipped": skipped,
        "escalated": escalated,
        "results": results,
    }


class EnvOrphanReaper:
    """Periodic background reaper that reconciles on startup and sweeps every 5 minutes."""

    def __init__(
        self,
        *,
        interval_seconds: float = DEFAULT_REAP_INTERVAL_SECONDS,
        pool=None,
    ) -> None:
        self.interval_seconds = max(5.0, float(interval_seconds))
        self._pool = pool
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def reconcile_on_startup(self) -> dict[str, Any]:
        """Run one immediate reconciliation sweep on control-plane startup."""
        return await reap_orphan_instances(
            trigger_reason="startup_reconcile",
            pool=self._pool,
        )

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="looper-env-orphan-reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def _loop(self) -> None:
        try:
            await self.reconcile_on_startup()
        except Exception:
            logger.warning("env_reaper startup reconcile failed", exc_info=True)
        while not self._stop_event.is_set():
            try:
                async with asyncio.timeout(self.interval_seconds):
                    await self._stop_event.wait()
                break
            except TimeoutError:
                pass
            try:
                await reap_orphan_instances(
                    trigger_reason="lease_expired_orphan",
                    pool=self._pool,
                )
            except Exception:
                logger.warning("env_reaper periodic sweep failed", exc_info=True)
