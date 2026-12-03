"""A runtime's "runs only the ..." refusal names only roles a compatible profile on it can be saved for.

The task Manager needs a Claude Code sandbox. A capability match is not enough to save one, so a refusal must
not name it for any other runtime.
"""

from __future__ import annotations

import pytest

from looper.agents.profile_registry import LegacyAgentProfile, LegacyProviderSpec, RegistryError, RuntimeSpec, check_roles
from looper.agents.runtimes import ADAPTERS, ROLE_CAPABILITIES, AuthKind, served_roles

_CANDIDATES = (*ROLE_CAPABILITIES, "task_manager")


def _profile(runtime_type: str) -> LegacyAgentProfile:
    adapter = ADAPTERS[runtime_type]
    runtime = RuntimeSpec(f"rt-{runtime_type}", runtime_type, runtime_type, "", adapter.capabilities)
    provider = LegacyProviderSpec("prov", "prov", AuthKind.API_KEY, adapter.protocols)
    return LegacyAgentProfile("p", f"{runtime_type}/m", runtime, provider, "m")


def _claimed(runtime_type: str) -> set[str]:
    """The role names in this runtime's allowlist refusal, or nothing when it has no allowlist."""
    adapter = ADAPTERS[runtime_type]
    served = served_roles(adapter)
    if served is None:
        return set()
    outsider = next(role for role in _CANDIDATES if role not in served)
    with pytest.raises(RegistryError) as caught:
        check_roles(_profile(runtime_type), [outsider])
    text = str(caught.value)
    marker = "runs only the "
    assert marker in text, text
    return {part.strip() for part in text.split(marker, 1)[1].split(",") if part.strip()}


def _saveable(runtime_type: str) -> set[str]:
    """Roles ``check_roles`` accepts, except a task Manager on anything but Claude Code."""
    accepted = set()
    for role in _CANDIDATES:
        try:
            check_roles(_profile(runtime_type), [role])
        except RegistryError:
            continue
        if role == "task_manager" and runtime_type != "claude-code":
            continue
        accepted.add(role)
    return accepted


@pytest.mark.parametrize("runtime_type", sorted(ADAPTERS))
def test_a_refusal_names_only_roles_a_compatible_profile_can_be_saved_for(runtime_type: str) -> None:
    served = served_roles(ADAPTERS[runtime_type])
    claimed = _claimed(runtime_type)
    assert claimed == (set() if served is None else set(served))
    assert claimed <= _saveable(runtime_type)
