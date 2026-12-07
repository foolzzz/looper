"""A schedule the operator turned off is not failing; one Looper paused still is.

``FAILING_PREDICATE`` is the only definition. ``failing`` and ``failing_count`` are the two readers,
and every Needs you surface reads one of them.
"""

import pytest

from looper.agents.unanswered_pushes import PauseReason
from looper.db import schedules
from tests.db_support import DSN, run_db

pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL")

_ALERTS = ("failures_alert_at", "stale_alert_at", "deadline_alert_at", "overlap_alert_at")


async def _project(pool) -> None:
    await pool.execute("INSERT INTO projects(id, name) VALUES ('p', 'p')")


async def _schedule(pool, schedule_id: str, *, enabled: bool, failures: int = 0,
                    alert: str | None = None, pause_reason: str | None = None) -> None:
    await pool.execute(
        "INSERT INTO schedules(id, name, project_id, cron, timezone, requirement, enabled, consecutive_failures) "
        "VALUES ($1, $1, 'p', '0 9 * * *', 'UTC', 'scheduled', $2, $3)",
        schedule_id, enabled, failures)
    if alert is not None:
        if alert not in _ALERTS:
            raise ValueError(alert)
        await pool.execute(f"UPDATE schedules SET {alert} = now() WHERE id = $1", schedule_id)
    if pause_reason is not None:
        await pool.execute(
            "UPDATE schedules SET enabled = false, pause_reason = $2, paused_at = now(), next_fire_at = NULL "
            "WHERE id = $1", schedule_id, pause_reason)


async def _ids(pool) -> set[str]:
    listed = {row["id"] for row in await schedules.failing(db=pool)}
    assert await schedules.failing_count(db=pool) == len(listed)
    return listed


def test_operator_disabled_schedule_is_not_failing(monkeypatch):
    """enabled false with an empty pause_reason, or PauseReason.OPERATOR, is not failing.

    The dashboard disable (``schedule_admin`` update) writes enabled false and leaves pause_reason empty.
    Stopping an unanswered question writes PauseReason.OPERATOR (``cost_holds.decide``). Counters and alerts
    left from earlier runs do not put either row back.
    """

    async def run(pool):
        await _project(pool)
        await _schedule(pool, "empty", enabled=False, failures=3, alert="failures_alert_at")
        await _schedule(pool, "operator", enabled=False, failures=3, alert="stale_alert_at",
                        pause_reason=PauseReason.OPERATOR.value)
        await _schedule(pool, "deadline", enabled=False, alert="deadline_alert_at")
        await _schedule(pool, "overlap", enabled=False, alert="overlap_alert_at",
                        pause_reason=PauseReason.OPERATOR.value)
        assert await _ids(pool) == set()

    run_db(run, monkeypatch)


def test_unanswered_pause_stays_failing(monkeypatch):
    """The pause Looper writes itself stays failing.

    ``PauseReason.UNANSWERED`` is the only reason a writer sets on a schedule Looper paused
    (``unanswered_pushes.claim_pause``). A row with no failure counter is still failing because of that
    reason; a row that also kept a failure counter stays too.
    """

    async def run(pool):
        await _project(pool)
        await _schedule(pool, "paused", enabled=False, pause_reason=PauseReason.UNANSWERED.value)
        await _schedule(pool, "paused_failing", enabled=False, failures=4,
                        pause_reason=PauseReason.UNANSWERED.value)
        assert await _ids(pool) == {"paused", "paused_failing"}

    run_db(run, monkeypatch)


def test_enabled_failing_schedule_stays_failing(monkeypatch):
    async def run(pool):
        await _project(pool)
        await _schedule(pool, "live", enabled=True, failures=2)
        await _schedule(pool, "healthy", enabled=True)
        assert await _ids(pool) == {"live"}

    run_db(run, monkeypatch)
