"""All-employee Work Ledger service scoped by ``manager_id`` (defaulting to ``"default"``).

Every Digital Employee (the default Manager and specialist ``manager-*`` instances) can read, write
and summarize its own isolated Work Ledger (``open / blocked / waiting_external / done``) without
cross-manager leakage. Omitting ``manager_id`` (or passing ``"default"`` / ``"manager"``) keeps 100%
backward compatibility with the default Manager's ledger.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from ..db import ledger as store

DEFAULT_MANAGER_ID = store.DEFAULT_MANAGER_SCOPE
WORK_BUCKETS = store.WORK_BUCKETS


def normalize_manager_id(manager_id: str | None = None) -> str:
    """Resolve an optional ``manager_id`` to ``"default"``, ``"all"``, or a validated specialist id."""
    return store.normalize_manager_id(manager_id)


async def list_items(
    *,
    manager_id: str | None = None,
    status: str | None = "open",
    kind: str | None = None,
    owner: str | None = None,
    project_id: str | None = None,
    limit: int = store.LIST_DEFAULT,
    added_in: tuple[str | None, str | None] | None = None,
    db: store.Db | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """List ledger items visible to ``manager_id`` (defaults to ``"default"``)."""
    scope = normalize_manager_id(manager_id)
    return await store.list_items(
        status=status,
        kind=kind,
        owner=owner,
        project_id=project_id,
        limit=limit,
        added_in=added_in,
        manager_id=scope,
        db=db,
    )


async def get_item(
    item_id: int | str,
    *,
    manager_id: str | None = None,
    added_in: tuple[str | None, str | None] | None = None,
    db: store.Db | None = None,
) -> dict[str, Any] | None:
    """Read one ledger item if visible in ``manager_id``'s scope."""
    number = store.parse_id(item_id) if isinstance(item_id, str) else item_id
    scope = normalize_manager_id(manager_id)
    return await store.get_item(number, added_in=added_in, manager_id=scope, db=db)


async def add_item(
    *,
    kind: str,
    title: str,
    actor: store.Actor,
    manager_id: str | None = None,
    detail: str = "",
    owner_kind: str | None = None,
    owner_ref: str | None = None,
    project_id: str | None = None,
    due_at: datetime | None = None,
    refs: Sequence[Mapping[str, str]] = (),
    quote: str | None = None,
    note: str | None = None,
    db: store.Db | None = None,
) -> dict[str, Any]:
    """Add a ledger item scoped to ``manager_id`` (default ``"default"``).

    Specialist managers automatically own items they create when ``owner_kind`` is omitted,
    keeping each Digital Employee's Work Ledger isolated.
    """
    scope = normalize_manager_id(manager_id)
    if scope == "all":
        raise store.LedgerRefused("invalid", "cannot write to manager_id 'all'")
    resolved_owner_kind = owner_kind
    resolved_owner_ref = owner_ref
    if resolved_owner_kind is None:
        if scope != DEFAULT_MANAGER_ID:
            resolved_owner_kind, resolved_owner_ref = "manager", scope
        else:
            resolved_owner_kind, resolved_owner_ref = "user", None
    scoped_actor = actor
    if scope != DEFAULT_MANAGER_ID and actor.manager_id is None:
        scoped_actor = store.Actor(
            kind=actor.kind,
            via=actor.via,
            actor_id=actor.actor_id,
            relayed_by=actor.relayed_by,
            manager_id=scope,
            channel_id=actor.channel_id,
            chat=actor.chat,
            message_id=actor.message_id,
            session_label=actor.session_label,
        )
    new = store.NewItem(
        kind=kind,
        title=title,
        detail=detail,
        owner_kind=resolved_owner_kind,
        owner_ref=resolved_owner_ref,
        project_id=project_id,
        due_at=due_at,
        refs=refs,
    )
    item = await store.apply("add", scoped_actor, new=new, quote=quote, note=note, db=db)
    item.pop("created", None)
    return item


async def update_item(
    action: str,
    item_id: int | str,
    *,
    actor: store.Actor,
    manager_id: str | None = None,
    note: str | None = None,
    quote: str | None = None,
    fields: Mapping[str, Any] | None = None,
    superseded_by: int | None = None,
    added_in: tuple[str | None, str | None] | None = None,
    db: store.Db | None = None,
) -> dict[str, Any]:
    """Apply ``action`` to ``item_id`` after verifying it is visible in ``manager_id``'s scope."""
    scope = normalize_manager_id(manager_id)
    if scope == "all":
        raise store.LedgerRefused("invalid", "cannot write to manager_id 'all'")
    number = store.parse_id(item_id) if isinstance(item_id, str) else item_id
    existing = await store.get_item(number, added_in=added_in, manager_id=scope, db=db)
    if existing is None:
        raise store.LedgerRefused("not_found", f"{store.format_id(number)} does not exist")
    return await store.apply(
        action,
        actor,
        item_id=number,
        note=note,
        quote=quote,
        fields=fields,
        superseded_by=superseded_by,
        db=db,
    )


async def summary(
    *,
    manager_id: str | None = None,
    limit: int = store.LIST_MAX,
    db: store.Db | None = None,
) -> dict[str, Any]:
    """Build a scoped Work Ledger summary (``open / blocked / waiting_external / done``)."""
    scope = normalize_manager_id(manager_id)
    items, more = await store.list_items(status=None, limit=limit, manager_id=scope, db=db)
    work = store.summarize_work_ledger(items, manager_id=scope)
    status_counts = await store.counts(manager_id=scope, db=db)
    waiting = await store.attention_count(manager_id=scope, db=db)
    return {
        "manager_id": scope,
        "work_counts": work["work_counts"],
        "status_counts": status_counts,
        "attention_count": waiting,
        "total": work["total"] + more,
    }
