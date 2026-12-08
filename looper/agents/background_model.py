"""The background model channel: a catalog value, or a typed missing outcome.

A runtime's side requests (titles, summaries, quick subagents) use the catalog entry's
``background_model``. When that value is missing, the channel is unset. It is not the launch's
main model. The typed record uses ``fallback_policy.EVENT_KIND`` (``profile_fallback``) with
reason ``background_model_missing``. ``event()`` itself needs two profiles, so a missing channel
builds the same record shape here with ``from`` and ``to`` left unset.
"""

from __future__ import annotations

from typing import Any

from .fallback_policy import EVENT_KIND

REASON = "background_model_missing"


def catalog_background(entry: Any) -> str | None:
    """The catalog background model, or None when the entry names none.

    An empty string is missing. This never substitutes another model.
    """
    if entry is None:
        return None
    name = getattr(entry, "background_model", None)
    if isinstance(name, str) and name.strip():
        return name
    return None


def missing_event() -> dict[str, Any]:
    """The typed record of a background channel whose catalog value is missing."""
    return {
        "event": EVENT_KIND,
        "use": "background",
        "from": None,
        "to": None,
        "reason": REASON,
        "cross_runtime": None,
    }


def missing_problem() -> str:
    """The model-use row problem: the event kind and the reason, visible on the settings page."""
    record = missing_event()
    return f"{record['event']}: {record['reason']}"
