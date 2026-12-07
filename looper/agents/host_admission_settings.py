"""Operator-only switch for host-level admission, independent of chat settings and of account admission."""

from __future__ import annotations

from ..db import system_settings
from . import host_admission
from .host_admission import Mode


def view() -> dict:
    return host_admission.snapshot()


async def update(mode: str | None) -> dict:
    """Persist the mode; null (or off) restores the default-off behavior and releases every waiter."""
    if mode is None:
        value = Mode.OFF
    else:
        try:
            value = Mode(mode)
        except ValueError as exc:
            raise ValueError("mode must be one of off, observe, enforce, or null") from exc
    await system_settings.put_settings(
        {host_admission.SETTING_KEY: None if value is Mode.OFF else value.value}
    )
    await host_admission.set_mode(value)
    return view()
