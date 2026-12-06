"""Launch-time loading and re-verification of per-use Agent Profile overrides."""

from __future__ import annotations

from ..db import model_use_profiles, profile_registry as db_profiles
from .agent_settings import (
    AgentSettings, AgentType, SettingsError, _check_profile_settings, load_agent_settings, profile_problem,
)
from .model_uses import REGISTRY, Incompatibility, selection_incompatibilities
from .profile_registry import RegistryError
from .runtimes.api.tools import ToolCall, ToolOutcome, ToolSpec

_BY_ID = {use.id: use for use in REGISTRY}


class OverrideUnavailable(RuntimeError):
    """A configured per-use override cannot launch now; never silently fall back to the inherited profile."""

    def __init__(self, use_id: str, profile_id: str, message: str, *, reason: str,
                 reasons: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.use_id = use_id
        self.profile_id = profile_id
        self.reason = reason
        self.reasons = reasons or (reason,)


class SideRunNoTools:
    """Empty in-process tool handler for independent side runs: no side-effecting or platform tools exist."""

    async def specs(self) -> list[ToolSpec]:
        return []

    async def call(self, call: ToolCall) -> ToolOutcome:
        return ToolOutcome(
            f"Tool {call.name!r} is unavailable in an independent side run.", is_error=True, ran=False,
        )


async def load_override_settings(
    use_id: str,
    role: AgentType,
    *,
    project_id: str | None = None,
    task_id: str | None = None,
    manager_id: str | None = None,
) -> AgentSettings | None:
    """Load and re-verify ``use_id``'s stored override, or return None when unset (default follow path).

    Re-checks profile validity, provider enablement, key presence, and use incompatibilities at launch time
    so post-save profile/provider/probe changes report a typed failure instead of silently falling back.
    """
    use = _BY_ID.get(use_id)
    if use is None or not use.independent:
        return None
    try:
        override_id = await model_use_profiles.selected(use_id)
    except Exception as exc:
        raise OverrideUnavailable(
            use_id, "", f"cannot load profile override for {use_id}: {exc}", reason="lookup_failed",
        ) from None
    if not override_id:
        return None
    try:
        settings = await load_agent_settings(
            role, project_id, task_id, profile_id=override_id, manager_session=False,
            manager_id=manager_id, wait=False, static=True,
        )
    except SettingsError as exc:
        reason = str((exc.details or {}).get("reason") or "profile_unavailable")
        raise OverrideUnavailable(use_id, override_id, str(exc), reason=reason) from None
    except RegistryError as exc:
        raise OverrideUnavailable(
            use_id, override_id, str(exc),
            reason=Incompatibility.BINDING_INVALID.value,
            reasons=(Incompatibility.BINDING_INVALID.value,),
        ) from None
    if settings.error:
        raise OverrideUnavailable(use_id, override_id, settings.error, reason="settings_error")
    present = await db_profiles.api_keys_set()
    reasons = selection_incompatibilities(use, settings.profile, present=present)
    if reasons:
        codes = tuple(reason.value for reason in reasons)
        raise OverrideUnavailable(
            use_id, override_id,
            f"Agent Profile {settings.profile.name!r} cannot run {use_id}: {', '.join(codes)}",
            reason=codes[0], reasons=codes,
        )
    if settings.profile_error:
        raise OverrideUnavailable(use_id, override_id, settings.profile_error, reason="profile_error")
    settings = await _check_profile_settings(settings, role, wait=False)
    if settings.profile_error:
        raise OverrideUnavailable(use_id, override_id, settings.profile_error, reason="profile_error")
    if problem := profile_problem(settings.profile, role):
        raise OverrideUnavailable(
            use_id, override_id, problem,
            reason=Incompatibility.BINDING_INVALID.value,
            reasons=(Incompatibility.BINDING_INVALID.value,),
        )
    return settings
