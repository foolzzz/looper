"""The enabled Managers the fleet could not start because the enabled limit was reached.

The state is process memory only: a skip is not a durable fact, and the fleet is a single process. It exists while
at least one enabled Manager is kept from running and clears as soon as that Manager starts (a place freed or the
limit raised); the needs-you attention section reads it directly, so no acknowledgement or cleanup is stored.
"""

from __future__ import annotations

# manager_id -> the limit that kept it from running, in the order the fleet reached each skip.
_skipped: dict[str, int] = {}


def mark_skipped(manager_id: str, limit: int) -> None:
    """Record that ``manager_id`` is enabled but not running because ``limit`` Managers already run."""
    _skipped.setdefault(manager_id, limit)


def clear(manager_id: str) -> None:
    """Drop the skip when the Manager starts; a no-op when it was not skipped."""
    _skipped.pop(manager_id, None)


def reset() -> None:
    _skipped.clear()


def skipped_items() -> list[dict[str, int | str]]:
    """The skipped Managers in skip order, each with the limit that applied; one entry per Manager."""
    return [{"manager_id": manager_id, "limit": limit} for manager_id, limit in _skipped.items()]
