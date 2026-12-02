"""While the sdk transport is selected, the ``dsh`` adapter starts no real role."""

from __future__ import annotations

from typing import Any

from .. import RuntimeUnsupported


class RoleRefused(RuntimeUnsupported):
    """A real role cannot start on the sdk path until tool composition exists."""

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
