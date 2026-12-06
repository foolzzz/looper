"""Hold platform writes until serve owns the normal stop signals."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class OutboundStartupGate:
    def __init__(self, timeout: float = 60.0) -> None:
        self._loop = asyncio.get_running_loop()
        self._created = self._loop.time()
        self._deadline = self._created + timeout
        self._open = asyncio.Event()
        self._held = 0
        self._waited: float | None = None
        self._fallback_caller: str | None = None

    @property
    def is_open(self) -> bool:
        return self._open.is_set()

    def release(self, *, fallback_caller: str | None = None) -> None:
        if self.is_open:
            return
        self._waited = self._loop.time() - self._created
        self._fallback_caller = fallback_caller
        self._open.set()
        if fallback_caller is None:
            logger.info("outbound gate open: stop handlers installed (held %d sends, waited %.3f s)",
                        self._held, self._waited)
        else:
            logger.warning("outbound gate open by fallback after %.3f s: waiting %s", self._waited, fallback_caller)

    async def wait(self, caller: str) -> None:
        if self.is_open:
            return
        self._held += 1
        try:
            async with asyncio.timeout(max(0.0, self._deadline - self._loop.time())):
                await self._open.wait()
        except TimeoutError:
            self.release(fallback_caller=caller)

    async def wait_until_open(self) -> None:
        """Wait for the gate before a background worker looks for work."""
        await self._open.wait()

    def status(self) -> dict[str, Any]:
        return {
            "open": self.is_open,
            "held_sends": self._held,
            "waited_seconds": self._waited,
            "fallback_count": int(self._fallback_caller is not None),
            "fallback_caller": self._fallback_caller,
        }

    def checks(self) -> list[dict[str, str]]:
        if self._fallback_caller is None:
            return []
        return [{
            "id": "outbound_startup_gate",
            "label": "Outbound startup gate",
            "status": "warn",
            "detail": f"Opened by fallback after {self._waited:.3f} s while waiting for {self._fallback_caller}",
            "fix": "Check startup for work waiting on a channel write before stop handler installation.",
        }]


def outbound_startup_status(registry: Any) -> dict[str, Any]:
    gate = getattr(registry, "outbound_gate", None)
    return {"outbound_startup_gate": gate.status()} if gate is not None else {}
