"""Named, checked assignments of Agent Profiles to the global model uses."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType

from ..db import agent_setting_layers, profile_registry as db
from . import agent_settings
from .model_uses import (
    REGISTRY, Follows, _parse_profile, _stored_overrides, count_overrides, counted_roles, incompatibilities,
)
from .runtimes import ADAPTERS
from .ops import ErrorCode, OpError
from .profile_registry import ResolvedAgentProfile

SETTABLE = {use.id: use for use in REGISTRY if use.follows is None}
_SONNET = "agent-claude-code-sonnet-5-5"
_OPUS = "agent-claude-code-opus"
_CLAUDE_BY_ROLE = {
    "explorer": _SONNET,
    "task_manager": _SONNET,
    "leads_check": "agent-claude-code-haiku-5-5",
    "advisor": "agent-claude-code-fable-5-2",
    "advice_check": _SONNET,
    "outbound_check": _SONNET,
    "memory_draft": _SONNET,
    "memory_retro": None,
}
CLAUDE = MappingProxyType({key: _CLAUDE_BY_ROLE.get(use.role.value, _OPUS) for key, use in SETTABLE.items()})
_FLASH_ROLES = {"processor", "leads_check", "advice_check"}
DEEPSEEK = MappingProxyType({
    key: "dsh/deepseek-flash" if use.role.value in _FLASH_ROLES else "dsh/deepseek-v4-pro"
    for key, use in SETTABLE.items()
})
_DEEPSEEK_MODELS = {
    "dsh/deepseek-v4-pro": ("deepseek-v4-pro[1m]", "deepseek-flash"),
    "dsh/deepseek-flash": ("deepseek-flash[1m]", "deepseek-flash"),
}


@dataclass(frozen=True)
class Assignment:
    profile_id: str | None
    profile_name: str = ""


@dataclass(frozen=True)
class Mode:
    key: str
    name: str
    assignments: dict[str, Assignment]

    @property
    def builtin(self) -> bool:
        return self.key in ("claude", "deepseek")


def _deepseek_reasons(profile: ResolvedAgentProfile, name: str) -> list[str]:
    resolved = profile.resolved_model
    model = resolved.model
    model_name, background = _DEEPSEEK_MODELS[name]
    reasons = []
    if (profile.runtime.type != "dsh" or model.protocol.value != "anthropic-messages"
            or resolved.endpoint.base_url.rstrip("/") != "https://api.deepseek.com/anthropic"
            or model.name != model_name or model.background_model != background
            or profile.effort not in (None, "high") or profile.agent_teams):
        reasons.append("binding_invalid")
    if None in (model.input_usd_per_mtok, model.output_usd_per_mtok,
                model.cache_read_usd_per_mtok, model.cache_write_usd_per_mtok):
        reasons.append("prices_incomplete")
    return reasons


class Snapshot:
    def __init__(self, rows, layers, present, overrides):
        self.names = {row["id"]: row["name"] for row in rows}
        self.profiles = {row["id"]: _parse_profile(row) for row in rows}
        self.present = present
        self.overrides = overrides
        self.active = None
        resolved_by_role = {use.role: agent_settings.resolve(use.role, layers) for use in SETTABLE.values()}
        self.current = {
            key: (None if use.no_default and resolved.profile_source is agent_settings.Layer.BUILTIN
                  else resolved.profile.id)
            for key, use in SETTABLE.items() for resolved in (resolved_by_role[use.role],)
        }
        ids_by_name: dict[str, list[str]] = {}
        for profile_id, name in self.names.items():
            ids_by_name.setdefault(name, []).append(profile_id)
        self.deepseek_ids = ids_by_name
        self.modes = {
            "claude": Mode("claude", "claude", {
                key: Assignment(value, self.names.get(value, "")) for key, value in CLAUDE.items()
            }),
            "deepseek": Mode("deepseek", "deepseek", {
                key: Assignment(ids[0] if len(ids) == 1 else None, name)
                for key, name in DEEPSEEK.items() for ids in (ids_by_name.get(name, []),)
            }),
        }

    def mode(self, key: str) -> Mode:
        if key not in self.modes:
            raise OpError(ErrorCode.NOT_FOUND, f"Unknown model mode {key!r}")
        return self.modes[key]

    def deviations(self, mode: Mode) -> list[dict]:
        return [
            {"use_id": key, "current_profile_id": self.current[key],
             "current_profile_name": self.names.get(self.current[key], ""),
             "assigned_profile_id": assignment.profile_id, "assigned_profile_name": assignment.profile_name}
            for key, assignment in mode.assignments.items()
            if key in self.current and self.current[key] != assignment.profile_id
        ]

    def matching(self) -> list[str]:
        return [mode.key for mode in self.modes.values()
                if mode.assignments.keys() == SETTABLE.keys() and not self.deviations(mode)
                and all(item.profile_id is not None or SETTABLE[key].no_default and not item.profile_name
                        for key, item in mode.assignments.items())]

    def current_key(self) -> str | None:
        if self.active in self.modes:
            return self.active
        matches = self.matching()
        if "claude" in matches:
            return "claude"
        return matches[0] if len(matches) == 1 else None

    async def view(self, mode: Mode, *, pool=None) -> dict:
        items = []
        by_role: dict[agent_settings.AgentType, set[str | None]] = {}
        for key, use in SETTABLE.items():
            if key in mode.assignments:
                by_role.setdefault(use.role, set()).add(mode.assignments[key].profile_id)
        for use in REGISTRY:
            key = use.id
            reasons = []
            source = key
            if use.follows is Follows.SEAT:
                source = "worker"
                if mode.assignments.get(source) != mode.assignments.get("reviewer"):
                    reasons.append("seat_profiles_differ")
            elif use.follows is not None:
                source = use.role.value
            assignment = mode.assignments.get(source)
            if assignment is None:
                reasons.append("unknown_use")
                assignment = Assignment(None)
            elif assignment.profile_id is None:
                if mode.key == "deepseek":
                    choices = self.deepseek_ids.get(assignment.profile_name, [])
                    reasons.append("profile_name_ambiguous" if choices else "profile_missing")
                elif not use.no_default:
                    reasons.append("unknown_profile")
            elif assignment.profile_id not in self.profiles:
                reasons.append("profile_missing")
            elif (profile := self.profiles[assignment.profile_id]) is None:
                reasons.append("binding_invalid")
            else:
                reasons.extend(reason.value for reason in incompatibilities(use, profile, present=self.present))
                if key == "task_manager":
                    try:
                        await agent_settings.check_task_manager_choice(profile.id, operator=True, pool=pool)
                    except agent_settings.SettingsError as exc:
                        reasons.append(exc.details["reason"])
                if mode.key == "deepseek":
                    if isinstance(profile, ResolvedAgentProfile):
                        reasons.extend(_deepseek_reasons(profile, assignment.profile_name))
                    else:
                        reasons.append("binding_invalid")
                if (isinstance(profile, ResolvedAgentProfile) and profile.runtime.type == "dsh"
                        and ADAPTERS["dsh"].task_manager_launch and profile.resolved_model.provider.env):
                    reasons.append("provider_env_unsupported")
            if use.follows is None and len(by_role.get(use.role, ())) > 1:
                reasons.append("shared_role_layer")
            items.append({
                "use_id": key, "profile_id": assignment.profile_id,
                "profile_name": self.names.get(assignment.profile_id, assignment.profile_name),
                "follows": use.follows.value if use.follows else None,
                "reasons": list(dict.fromkeys(reasons)),
                "overrides": count_overrides(counted_roles(use), self.overrides),
            })
        return {
            "key": mode.key, "name": mode.name, "builtin": mode.builtin,
            "usable": not any(item["reasons"] for item in items), "items": items,
            "current": self.current_key() == mode.key,
            "deviations": self.deviations(mode),
        }


async def snapshot(*, pool=None) -> Snapshot:
    rows = await db.list_profiles(pool=pool)
    layers = agent_settings.index_layers(await agent_setting_layers.list_layers(pool=pool), None)
    return Snapshot(rows, layers, await db.api_keys_set(pool=pool), await _stored_overrides(pool=pool))


async def list_modes() -> dict:
    state = await snapshot()
    return {
        "modes": [await state.view(mode) for mode in state.modes.values()],
        "current_key": state.current_key(),
        "matching_keys": state.matching(),
        "assignments": state.current,
    }


async def get_mode(key: str) -> dict:
    state = await snapshot()
    return await state.view(state.mode(key))
