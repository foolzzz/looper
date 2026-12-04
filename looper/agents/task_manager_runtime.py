"""Which runtimes may run the task Manager, decided by capability and the direct-sandbox requirement.

One decision for every entry that reaches it (saving a role or use profile, a task's own profile, a draft, clearing a
choice, the model-uses view and the launch): ``problem`` answers from the runtime adapter's declarations, never from
a runtime's name. A runtime Looper cannot start the task Manager on at all is ``unsupported``. Of the others, one
without a shell sandbox is refused only while ``chat_settings.task_manager_direct_sandbox`` is ``required``.
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any

from . import chat_settings

SETTING = "task_manager_direct_sandbox"
# The reason of the refusal (and of the model-uses incompatibility) that names the setting.
SANDBOX_REQUIRED_REASON = "sandbox_required_runtime_unsupported"
# The reason of the factual notice a save or the model-uses view carries for a runtime without a sandbox.
NO_SANDBOX_NOTICE_REASON = "task_manager_runtime_without_sandbox"

_NOTICE_MESSAGE = (
    "This runtime has no OS shell sandbox. The task Manager will face task content with an unrestricted shell in "
    "the operator's checkout; only the tool policy and the MCP boundary still apply.")
_NOTICE_FIXES = (
    "Choose an Agent Profile on a runtime with a shell sandbox (Claude Code).",
    f"Set {SETTING} to required: a profile that cannot sandbox is then refused.",
)


class Problem(StrEnum):
    UNSUPPORTED = "unsupported"  # Looper cannot start the task Manager on this runtime
    SANDBOX_REQUIRED = "sandbox_required"  # it can, but has no sandbox and the setting requires one


def _adapter(runtime_type: str) -> Any:
    from .runtimes import ADAPTERS

    return ADAPTERS.get(runtime_type)


def problem(runtime_type: str) -> Problem | None:
    """Why the task Manager cannot run on ``runtime_type`` now, or None."""
    adapter = _adapter(runtime_type)
    if adapter is None or not adapter.task_manager_launch:
        return Problem.UNSUPPORTED
    if chat_settings.task_manager_direct_sandbox() == "required" and not adapter.shell_sandbox:
        return Problem.SANDBOX_REQUIRED
    return None


def sandbox_required_text(profile_name: str) -> str:
    return (f"Profile {profile_name}: its runtime has no shell sandbox and {SETTING} is required; "
            f"an operator can set {SETTING} to not_required.")


def notice(runtime_type: str) -> dict[str, Any] | None:
    """The typed, factual notice for a runtime that can host the task Manager without a sandbox, or None.

    Only while the sandbox is not required: with it required such a runtime is refused instead.
    """
    adapter = _adapter(runtime_type)
    if adapter is None or not adapter.task_manager_launch or adapter.shell_sandbox:
        return None
    if chat_settings.task_manager_direct_sandbox() == "required":
        return None
    return {"reason": NO_SANDBOX_NOTICE_REASON, "message": _NOTICE_MESSAGE, "fixes": [*_NOTICE_FIXES]}


async def in_use_notice(profile_id: str) -> dict[str, Any] | None:
    """The notice for a profile an edit just changed, when the task Manager is among the roles that select it."""
    from .profile_registry import _selected_roles

    if "task_manager" not in await _selected_roles(profile_id):
        return None
    return await save_notice(profile_id)


async def save_notice(profile_id: str | None) -> dict[str, Any] | None:
    """The notice for the profile a save just chose for the task Manager (None: cleared, unknown or sandboxed)."""
    if not profile_id:
        return None
    from ..db import profile_registry as db
    from .profile_registry import AgentProfile

    row = await db.get_profile(profile_id)
    if row is None:
        return None
    try:
        return notice(AgentProfile.from_row(row).runtime.type)
    except (KeyError, TypeError, ValueError):
        return None
