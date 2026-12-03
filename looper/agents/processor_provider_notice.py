"""The notice a save carries when it changes which provider a subscription's processor runs on.

A subscription's processor sends the subscription's pending messages (at most ``max_events``, sent within the last
``max_age_minutes``) to the provider of the Agent Profile it runs on, and that provider bills the run. A refused
subscription keeps its cursor, so the first run after a save that makes it runnable reads its whole held-back window
at once. Nothing bounds this further and nothing is skipped: the save only says it, as a fact, so the operator
sees what the next run will do.

``snapshot`` reads the provider every enabled subscription in the save's reach would run on, before the save;
``notices`` reads it again after and returns one typed notice per subscription whose provider changed. Reach: the
processor's role layer (every subscription), its role layer in a project (that project's), a schedule's own choice
(that schedule). The notice is a field of the save's answer only when there is one, so an answer is otherwise what it
was before.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from ..db import connection as db_connection
from .agent_settings import AgentType, load_agent_settings

logger = logging.getLogger(__name__)

KIND = "processor_provider_change"
NOTICES_MAX = 50  # a save's answer carries at most this many; ``notices_omitted`` counts the rest

# A provider the processor would run on, or None when it would not run (refused, or unreadable).
Provider = tuple[str, str] | None
Snapshot = dict[str, tuple[Mapping[str, Any], Provider]]


async def _subscriptions(project_id: str | None, schedule_id: str | None) -> list[dict[str, Any]]:
    rows = await db_connection.get_pool().fetch(
        """
        SELECT s.id, s.name, s.project_id, sub.max_events, sub.max_age_minutes, sub.cursor_seq, sub.source_id,
               sub."window" AS window_mode
        FROM schedules s JOIN subscriptions sub ON sub.schedule_id = s.id
        WHERE s.kind = 'subscription' AND s.enabled
          AND ($1::text IS NULL OR s.project_id = $1) AND ($2::text IS NULL OR s.id = $2)
        ORDER BY s.id
        """, project_id, schedule_id)
    return [dict(row) for row in rows]


async def _provider(row: Mapping[str, Any]) -> Provider:
    try:
        settings = await load_agent_settings(AgentType.PROCESSOR, row["project_id"], schedule_id=row["id"],
                                             wait=False)
    except Exception:
        logger.warning("cannot read the processor's profile of subscription %s", row["id"], exc_info=True)
        return None
    if settings.error or settings.profile_error:
        return None
    provider = settings.profile.provider
    return provider.id, provider.name


async def snapshot(*, project_id: str | None = None, schedule_id: str | None = None) -> Snapshot:
    """Each enabled subscription in reach (all of them; one project's; one schedule) with the provider its processor
    would run on now."""
    return {row["id"]: (row, await _provider(row)) for row in await _subscriptions(project_id, schedule_id)}


async def _has_pending(row: Mapping[str, Any]) -> bool:
    """Whether any stored message lies in the subscription's window: after its cursor (a lookback window ignores
    the cursor), up to what the source committed, sent within ``max_age_minutes``. Whether the subscription's own
    filter keeps it is for the run to say."""
    cursor = 0 if row["window_mode"] == "lookback" else row["cursor_seq"]
    return bool(await db_connection.get_pool().fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM source_events e JOIN event_sources src ON src.id = e.source_id
            WHERE e.source_id = $1 AND e.seq > $2 AND e.seq <= src.committed_seq
              AND e.sent_at >= now() - make_interval(mins => $3))
        """, row["source_id"], cursor, row["max_age_minutes"]))


async def notices(before: Snapshot, *, project_id: str | None = None, schedule_id: str | None = None,
                  ) -> dict[str, Any]:
    """``{"notices": [...]}`` (plus ``notices_omitted`` past ``NOTICES_MAX``) for the subscriptions whose provider
    changed since ``before``, or ``{}``.

    A subscription gets one when its processor now runs on a provider other than the one it ran on, and a message
    can go to it: a change between two providers always; one from "would not run" only when its window holds a
    stored message (otherwise nothing is held back). None when it no longer runs, when the provider is the same, and
    for a subscription that was not enabled when the save started."""
    found: list[dict[str, Any]] = []
    for row in await _subscriptions(project_id, schedule_id):
        if row["id"] not in before:
            continue
        _, was = before[row["id"]]
        now = await _provider(row)
        if now is None or now == was or (was is None and not await _has_pending(row)):
            continue
        found.append({"kind": KIND, "provider_id": now[0], "provider": now[1],
                      "previous_provider": was[1] if was else None, "schedule_id": row["id"],
                      "schedule_name": row["name"], "project_id": row["project_id"],
                      "max_events": row["max_events"], "max_age_minutes": row["max_age_minutes"]})
    if not found:
        return {}
    answer: dict[str, Any] = {"notices": found[:NOTICES_MAX]}
    if len(found) > NOTICES_MAX:
        answer["notices_omitted"] = len(found) - NOTICES_MAX
    return answer
