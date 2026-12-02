"""While the sdk transport is selected, the ``dsh`` adapter does not launch the CLI or the Node runner."""

from __future__ import annotations

from typing import Any

_REFUSAL = "DSH sdk transport does not launch the CLI or the node runner"


def install() -> Any:
    """Point ``ADAPTERS['dsh']`` at a runtime that refuses the other two launch paths.

    Returns the adapter that was installed, so ``restore`` can put it back.
    """
    from .. import ADAPTERS, RuntimeUnsupported
    from ..dsh import DshRuntime

    class SdkBoundRuntime(DshRuntime):
        def resident_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RuntimeUnsupported(_REFUSAL)

        def run_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RuntimeUnsupported(_REFUSAL)

        def resume_args(self, session_id: str) -> list[str]:
            raise RuntimeUnsupported(_REFUSAL)

        def hosted_run(self, executable: str, **kwargs: Any) -> Any:
            raise RuntimeUnsupported(_REFUSAL)

        def resident_session(self, label: str) -> Any:
            raise RuntimeUnsupported(_REFUSAL)

        def consult_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RuntimeUnsupported(_REFUSAL)

        def steer_command(self, executable: str, **kwargs: Any) -> list[str]:
            raise RuntimeUnsupported(_REFUSAL)

    previous = ADAPTERS.get("dsh")
    ADAPTERS["dsh"] = SdkBoundRuntime()
    return previous


def restore(previous: Any) -> None:
    """Put the previous ``dsh`` adapter back. A missing previous value leaves the map unchanged."""
    if previous is None:
        return
    from .. import ADAPTERS
    ADAPTERS["dsh"] = previous
