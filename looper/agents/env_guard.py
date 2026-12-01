"""Who may change what every later run gets: a settings layer's ``env``, and a provider's endpoints and ``env``.

Only the operator (the dashboard or the operator credential) and, in the Manager's chat, the paths that ask the
operator first. An API client is a local program acting for the operator, not the operator: its change is refused,
never offered for its own confirmation. This module is that rule for every write path
(``tests/test_env_write_guard.py`` lists them).

A client may send a stored value back unchanged (a read-modify-write body). The value is then left out of what is
written, so a request can never restore one the operator changed meanwhile.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..db import agent_setting_layers as db_layers
from . import profile_registry
from .agent_settings import EMPTY_LAYER, AgentType, Layer, index_layers, layer_update
from .ops import ErrorCode, OpError

LAYER_REFUSAL = "env changes need the operator: use the dashboard or the operator credential"
PROVIDER_REFUSAL = "endpoint and env changes need the operator: use the dashboard or the operator credential"
PROVIDER_GUARDED = ("endpoints", "env")


def _refused(message: str) -> OpError:
    return OpError(ErrorCode.FORBIDDEN, message)


def _env(entries: Any) -> dict[str, Any]:
    return {entry["key"]: entry["value"] for entry in entries or ()}


def _endpoints(entries: Any) -> dict[str, tuple[Any, bool]]:
    return {entry["protocol"]: (entry.get("base_url"), bool(entry.get("use_runtime_default")))
            for entry in entries or ()}


_COMPARED = {"env": _env, "endpoints": _endpoints}


async def layer_data(client: bool, data: Any, scope: Layer, role: AgentType | None,
                     project_id: str | None) -> Any:
    """A layer update as this caller may write it. ``client``: the call is an API client's. Raises ``OpError`` for a
    client's change of the layer's ``env`` (a variable added, changed, removed or no longer inherited), and
    ``SettingsError`` for an update the layer itself would refuse."""
    if not client or not isinstance(data, Mapping) or "env" not in data:
        return data
    wanted = layer_update(dict(data), scope, role)["env"]
    layers = index_layers(await db_layers.list_layers(project_id), project_id)
    if _env(wanted) != dict(layers.get((scope, role), EMPTY_LAYER).env):
        raise _refused(LAYER_REFUSAL)
    return {name: value for name, value in data.items() if name != "env"}


async def provider_data(client: bool, data: Mapping[str, Any], provider_id: str | None) -> dict[str, Any]:
    """A provider registration (``provider_id`` None) or update as this caller may write it. Raises ``OpError`` for a
    client that gives a new provider endpoints or ``env``, or changes a stored one's; raises as the registry does for
    an update it would refuse."""
    given = [name for name in PROVIDER_GUARDED if name in data]
    if not client or not given:
        return dict(data)
    if provider_id is None:
        raise _refused(PROVIDER_REFUSAL)
    after = await profile_registry.preview_provider_update(provider_id, dict(data))
    accounts = (await profile_registry.list_providers())["providers"]
    before = next(account for account in accounts if account["provider_id"] == provider_id)
    if any(_COMPARED[name](after[name]) != _COMPARED[name](before[name]) for name in given):
        raise _refused(PROVIDER_REFUSAL)
    return {name: value for name, value in data.items() if name not in PROVIDER_GUARDED}


def imported_layer(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import that would change a layer's ``env``."""
    if client and _env((current or {}).get("env")) != _env(values.get("env")):
        raise _refused(LAYER_REFUSAL)


def imported_provider(client: bool, current: Mapping[str, Any] | None, values: Mapping[str, Any]) -> None:
    """Refuse a client's configuration import that would add a provider, or change one's endpoints or ``env``."""
    if client and (current is None or any(
            read(current[name]) != read(values[name]) for name, read in _COMPARED.items())):
        raise _refused(PROVIDER_REFUSAL)
