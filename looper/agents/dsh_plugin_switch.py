"""The experimental switch for DSH plugins on an Agent Profile: off unless an operator turns it on.

It is Looper's own flag, stored beside the other system settings and read from the database each time (a save and a
launch always see the operator's latest answer, whichever process asks). While it is off a profile cannot gain
plugins and a launch plan for a profile that has them is refused. It is not part of the chat settings view or the
Manager's settings tool: its operations are operator-only (``v1_domains.dsh_plugins``).
"""

from __future__ import annotations

from typing import Any

from ..db import system_settings as db_settings
from .engine_options import SWITCH_KEY

DEFAULT_ENABLED = False


async def enabled() -> bool:
    return (await db_settings.get_settings([SWITCH_KEY])).get(SWITCH_KEY) == "true"


async def view() -> dict[str, bool]:
    return {"enabled": await enabled()}


async def update(value: Any) -> dict[str, bool]:
    """Set the switch; ``None`` restores the default (off). Anything but true, false or null is refused."""
    if value is not None and not isinstance(value, bool):
        raise ValueError("the DSH plugins switch takes true, false or null")
    await db_settings.put_settings({SWITCH_KEY: None if value is None else ("true" if value else "false")})
    return await view()
