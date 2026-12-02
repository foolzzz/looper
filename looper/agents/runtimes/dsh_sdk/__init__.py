"""Default-off stdio transport for ``dsh --profile sdk``.

One process per session, framed as newline-delimited JSON-RPC. ``[runtimes]
dsh = "sdk"`` selects it. ``"runner"`` (the default) and ``"cli"`` are unchanged.
"""

from __future__ import annotations

from .errors import NotSupportedYet, ProcessFailed, ProtocolViolation, SdkError, SessionExists
from .manager import (
    SessionManager, current, default_ceiling, enable, patch_for_launch, sdk_command,
)
from .process import ProcessState, PromptAnswer, ResourceClass, ServerInfo, ShutdownBudget
from .runtime import RoleRefused

__all__ = [
    "NotSupportedYet",
    "ProcessFailed",
    "ProcessState",
    "PromptAnswer",
    "ProtocolViolation",
    "ResourceClass",
    "RoleRefused",
    "SdkError",
    "ServerInfo",
    "SessionExists",
    "SessionManager",
    "ShutdownBudget",
    "current",
    "default_ceiling",
    "enable",
    "patch_for_launch",
    "sdk_command",
]
