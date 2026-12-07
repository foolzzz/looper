"""Typed extension points that later changes fill in. Each one is a no-op here.

Platform tools, per-request admission and usage, the read-only guard, plugin
selection and cancel stay out of this layer. A caller can hold the objects and
see that invoking them does not change a patch, a prompt or a process.
"""

from __future__ import annotations

from typing import Any

from .errors import NotSupportedYet


class PlatformToolsHook:
    """Not used: the platform tools are a Looper-shipped plugin (``dsh_sdk_composition.PlatformTools``) that forwards
    to the serve's agent API; the composition adds it to the launch patch, not this hook."""

    def apply(self, patch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return patch


class AdmissionHook:
    """Later: each model request carries a per-session token to a loopback gateway."""

    def before_prompt(self, session_id: str, text: str) -> None:
        return None


class ReadOnlyGuardHook:
    """Later: a small plugin refuses write tools the profile did not allow."""

    def apply(self, patch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return patch


class PluginHook:
    """Later: the Agent Profile's plugins are copied into the launch patch."""

    def apply(self, patch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return patch


class CancelHook:
    """Later: cancel ends the process with SIGTERM, then resumes.

    A message that arrives while a turn is running is the next turn, not an
    insertion into the running trace. This method does not send that message
    and does not signal the process.
    """

    def cancel(self, session_id: str) -> None:
        raise NotSupportedYet("cancel is not supported yet")


class SdkHooks:
    """The five hooks, constructed once per manager."""

    def __init__(self) -> None:
        self.platform_tools = PlatformToolsHook()
        self.admission = AdmissionHook()
        self.read_only = ReadOnlyGuardHook()
        self.plugins = PluginHook()
        self.cancel = CancelHook()
