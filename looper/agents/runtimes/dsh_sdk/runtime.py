"""While the sdk transport is selected, the ``dsh`` adapter starts no real role."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import RuntimeUnsupported


@dataclass(frozen=True)
class SdkCapability:
    """What this transport may start. The composition change sets ``composition_ready``."""

    composition_ready: bool = False


_capability = SdkCapability()


def capability() -> SdkCapability:
    """The flag installed in this process. The default refuses real roles."""
    return _capability


def set_capability(flag: SdkCapability) -> SdkCapability:
    """Install ``flag`` and return the previous one.

    The composition change calls this with ``composition_ready=True`` once it
    can build a real role on this path. Until then ``start`` refuses every role.
    """
    global _capability
    if not isinstance(flag, SdkCapability):
        raise TypeError("sdk capability must be SdkCapability")
    previous = _capability
    _capability = flag
    return previous


def composed_roles() -> frozenset[str]:
    """The roles the launch composition has a tool set for (today the Worker only)."""
    from ..dsh_sdk_composition import MODEL_VISIBLE_TOOLS

    return frozenset(MODEL_VISIBLE_TOOLS)


def real_role_allowed(role: str | None = None) -> bool:
    """True when ``composition_ready`` is set and, for a named ``role``, the composition covers that role.

    The flag alone never opens a role the composition has no tool set for."""
    if not _capability.composition_ready:
        return False
    return role is None or role in composed_roles()


class RoleRefused(RuntimeUnsupported):
    """A real role cannot start on the sdk path until the composition flag is set."""

    code = "role_refused"

    def __init__(self, role: str) -> None:
        super().__init__(
            "DSH sdk transport does not start role "
            f"{role} until tool composition is available"
        )
        self.role = role


def install() -> Any:
    """Point ``ADAPTERS['dsh']`` at a runtime that refuses the other two launch paths.

    Returns the adapter that was installed, so ``restore`` can put it back.
    """
    from .. import ADAPTERS
    from ..dsh import DshRuntime

    class SdkBoundRuntime(DshRuntime):
        def resident_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RoleRefused("resident")

        def run_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RoleRefused("run")

        def resume_args(self, session_id: str) -> list[str]:
            raise RoleRefused("resume")

        def hosted_run(self, executable: str, **kwargs: Any) -> Any:
            raise RoleRefused("hosted")

        def resident_session(self, label: str) -> Any:
            raise RoleRefused("resident")

        def consult_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RoleRefused("consult")

        def steer_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RoleRefused("steer")

    previous = ADAPTERS.get("dsh")
    ADAPTERS["dsh"] = SdkBoundRuntime()
    return previous


def restore(previous: Any) -> None:
    """Put the previous ``dsh`` adapter back. A missing previous value leaves the map unchanged."""
    if previous is None:
        return
    from .. import ADAPTERS
    ADAPTERS["dsh"] = previous
