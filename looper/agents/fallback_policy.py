"""Whether an Agent Profile's fallback may start a different runtime, and how a chain is described.

A profile's ``fallback_profile_id`` names the profile a launch moves to when the first one cannot start or
fails with a fallback-worthy error. The target may use another runtime or another provider account, which
then sees the run's data. This module keeps the operator's switch for that and the shared descriptions:

- ``model_uses.cross_runtime_fallback`` is ``allow`` or ``refuse``. No row means ``allow``: launches behave
  exactly as before. ``refuse`` makes a launch whose fallback would change the runtime or the provider fail with the typed code
  ``cross_runtime_fallback_refused`` instead of starting the other runtime. A stored value that is not one of
  the two, or a store that cannot be read, counts as ``refuse``: a security switch fails closed.
- ``chain`` / ``describe`` name the fallback chain of a profile with each step's runtime and provider, and flag a
  chain that crosses with the typed code ``cross_runtime_fallback``.
- ``event`` is the typed record written when a fallback fires or is refused.
- ``unreadable_settings`` covers the launches whose settings cannot be read: they would start the built-in
  default (Claude Code with the service's own login) instead of any profile the operator chose. Under ``refuse``
  (also when the switch itself cannot be read) such a launch fails with ``unreadable_settings_refused``; under
  ``allow`` it starts as before and the typed record says so.

A step "crosses" when the runtime type (``AgentProfile.runtime.type``: claude-code, codex, dsh, ...) OR the
provider (``AgentProfile.provider.id``, the identity a kept run's adoption compares) changes: two profiles of one
runtime type on different provider accounts (another vendor, an API key against a subscription login) send the
run's data to different parties, so that is a crossing as well. The typed code keeps its historical name.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from ..db import system_settings

logger = logging.getLogger(__name__)

KEY = "model_uses.cross_runtime_fallback"
MAX_HOPS = 3  # the registry refuses longer chains when a profile is saved
CROSS_RUNTIME = "cross_runtime_fallback"
REFUSED = "cross_runtime_fallback_refused"
EVENT_KIND = "profile_fallback"
REFUSED_EVENT_KIND = "profile_fallback_refused"
UNREADABLE = "settings_unreadable"
UNREADABLE_REFUSED = "unreadable_settings_refused"
# The model uses whose launch walks a profile's fallback (``agent_settings.fallback_settings``).
FALLBACK_USES = frozenset({"manager", "manager.background", "planner", "worker", "reviewer", "gate"})


class Mode(str, Enum):
    ALLOW = "allow"
    REFUSE = "refuse"


DEFAULT = Mode.ALLOW


class CrossRuntimeFallbackRefused(RuntimeError):
    """A launch's fallback would change the runtime or the provider while the switch says ``refuse``."""

    code = REFUSED

    def __init__(self, from_profile: Mapping[str, str], to_profile: Mapping[str, str]) -> None:
        self.from_profile = dict(from_profile)
        self.to_profile = dict(to_profile)
        super().__init__(
            f"{REFUSED}: the fallback from {from_profile['name']!r} ({from_profile['runtime']}, "
            f"{from_profile['provider']}) to {to_profile['name']!r} ({to_profile['runtime']}, "
            f"{to_profile['provider']}) would change the runtime or the provider, and "
            f"{KEY} is {Mode.REFUSE.value}")


class UnreadableSettingsRefused(RuntimeError):
    """The settings layer cannot be read, so the launch would start the built-in default, and the switch says
    ``refuse``."""

    code = UNREADABLE_REFUSED

    def __init__(self, use: str, to_profile: Mapping[str, str], metadata: Mapping[str, Any]) -> None:
        self.use = use
        self.to_profile = dict(to_profile)
        self.metadata = dict(metadata)
        super().__init__(
            f"{UNREADABLE_REFUSED}: the settings for the {use} cannot be read, so the launch would start the "
            f"built-in default ({to_profile['runtime']}, {to_profile['provider']}) instead of a chosen profile, "
            f"and {KEY} is {Mode.REFUSE.value}")


async def load(*, pool=None) -> Mode:
    """The stored mode. No row is ``allow``; an unreadable or invalid value is ``refuse``."""
    try:
        stored = await system_settings.get_settings([KEY], pool=pool)
    except Exception:
        logger.warning("Could not read %s; refusing cross-runtime fallbacks", KEY, exc_info=True)
        return Mode.REFUSE
    if KEY not in stored:
        return DEFAULT
    try:
        return Mode(stored[KEY])
    except ValueError:
        logger.warning("Invalid %s; refusing cross-runtime fallbacks", KEY)
        return Mode.REFUSE


def checked(value: Any) -> str | None:
    """The row to store for ``value`` (None clears the row), or ValueError."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in {m.value for m in Mode}:
        raise ValueError(f"mode must be 'allow', 'refuse' or null (the default, {DEFAULT.value})")
    return value


async def update(value: Any, *, pool=None) -> Mode:
    await system_settings.put_settings({KEY: checked(value)}, pool=pool)
    return await load(pool=pool)


def _provider(profile: Any) -> tuple[str, str] | None:
    """The provider (id, name) of ``profile``; None for a profile whose model binding does not resolve."""
    try:
        return profile.provider.id, profile.provider.name
    except Exception:  # a binding that does not resolve (missing model, runtime and provider that do not pair)
        return None


def step(profile: Any) -> dict[str, str]:
    """One profile in a chain: its id, name, runtime type and provider (id and name; empty when unresolved)."""
    provider_id, provider = _provider(profile) or ("", "")
    return {"profile_id": profile.id, "name": profile.name, "runtime": profile.runtime.type,
            "provider_id": provider_id, "provider": provider}


def crosses(left: Any, right: Any) -> bool:
    """Whether a launch moving from ``left`` to ``right`` changes the runtime type or the provider. A profile
    whose provider cannot be resolved (an invalid model binding) counts as another provider: it fails closed.
    A different launcher under the same runtime type and provider does not cross: the provider is unchanged."""
    left_provider, right_provider = _provider(left), _provider(right)
    return (left.runtime.type != right.runtime.type or left_provider is None or right_provider is None
            or left_provider[0] != right_provider[0])


def chain(start: Any, profiles: Mapping[str, Any]) -> list[Any]:
    """The profiles ``start`` falls back to, in order, from ``profiles`` by id. Stops at a cycle, a missing or
    unreadable target, or ``MAX_HOPS`` (what the launch also stops at)."""
    found: list[Any] = []
    seen = {start.id}
    current = start
    while len(found) < MAX_HOPS and (target := profiles.get(getattr(current, "fallback_profile_id", None) or "")) is not None:
        if target.id in seen:
            break
        found.append(target)
        seen.add(target.id)
        current = target
    return found


def describe(start: Any, profiles: Mapping[str, Any]) -> dict[str, Any]:
    """``{"chain": [...], "cross_runtime": bool, "code": "cross_runtime_fallback" | None}`` for ``start``."""
    hops = chain(start, profiles)
    crossing = any(crosses(before, after) for before, after in zip([start, *hops], hops))
    return {"chain": [step(item) for item in hops], "cross_runtime": crossing,
            "code": CROSS_RUNTIME if crossing else None}


def event(use: str, source: Any, target: Any, reason: str) -> dict[str, Any]:
    """The metadata of a typed fallback record; ``source`` and ``target`` are profiles."""
    return {"event": EVENT_KIND, "use": use, "from": step(source), "to": step(target), "reason": reason,
            "cross_runtime": crosses(source, target)}


async def unreadable_settings(use: str, settings: Any, *, pool=None) -> dict[str, Any]:
    """The typed record of a launch that starts the built-in default because its settings cannot be read
    (``settings`` is what ``load_agent_settings`` returned with ``error`` set). Raises ``UnreadableSettingsRefused``
    (carrying the same record, kind ``profile_fallback_refused`` and a ``code``) under ``refuse``; under ``allow``
    returns the record for the caller to write and the launch goes on."""
    target = step(settings.profile)
    metadata = {"event": EVENT_KIND, "use": use, "from": None, "to": target, "reason": UNREADABLE,
                "cross_runtime": None}
    if await load(pool=pool) is Mode.REFUSE:
        raise UnreadableSettingsRefused(use, target, {**metadata, "event": REFUSED_EVENT_KIND,
                                                      "code": UNREADABLE_REFUSED})
    return metadata


def use_for(role: str) -> str:
    """The model use a fallback launch of ``role`` belongs to."""
    return role if role in FALLBACK_USES else "worker"


def notices(start: Any, profiles: Mapping[str, Any], mode: Mode) -> Sequence[dict[str, Any]]:
    """The typed save-time notice for a profile whose chain crosses (another runtime or provider) while ``mode`` is ``refuse``."""
    shown = describe(start, profiles)
    if mode is not Mode.REFUSE or not shown["cross_runtime"]:
        return []
    return [{"kind": CROSS_RUNTIME, "profile_id": start.id, "chain": [step(start), *shown["chain"]],
             "message": f"This fallback chain changes the runtime or the provider, and {KEY} is refuse: "
                        "launches that would fall back across that boundary fail instead."}]


async def save_notices(profile_id: str) -> list[dict[str, Any]]:
    """The save-time notices for the stored profile ``profile_id`` (empty unless the mode is ``refuse`` and its
    chain crosses). Reads only; a profile row that cannot be read is skipped."""
    from ..db import profile_registry as db
    from .model_uses import _parse_profile

    if await load() is not Mode.REFUSE:
        return []
    profiles: dict[str, Any] = {}
    for row in await db.list_profiles():
        # Resolved, as the listing view and a launch see it: an unresolved profile has no provider, so every chain
        # would read as crossing. A row that cannot be parsed at all is skipped.
        profile = _parse_profile(row)
        if profile is not None:
            profiles[profile.id] = profile
    start = profiles.get(profile_id)
    return list(notices(start, profiles, Mode.REFUSE)) if start is not None else []
