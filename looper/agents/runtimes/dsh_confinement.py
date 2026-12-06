"""DSH shell confinement on the host. The engine module owns the policy.

Until that module is installed, a bash session is named mode ``off``: no
launcher prefix and no change to the process that runs. A present engine is
called with the arguments it declares. An enforced prefix that is missing or
not absolute is a failure, and the process is not started.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_MECHANISMS = {"macos-seatbelt", "linux-bwrap"}


def shell_wire(
    *,
    cwd: str,
    add_dirs: Sequence[str] | None = None,
    home: str | None = None,
    runtime_root: str | None = None,
    project_id: str | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    """The ``shell_confinement`` object for one DSH bash session."""
    try:
        from .. import process_confinement
    except ImportError:
        return {"mode": "off"}
    prepare = getattr(process_confinement, "prepare_dsh_shell", None)
    if prepare is None:
        return {"mode": "off"}
    known = {
        "cwd": cwd,
        "add_dirs": list(add_dirs or []),
        "home": home,
        "runtime_root": runtime_root,
        "project_id": project_id,
        "role": role,
    }
    return _wire(_invoke(prepare, known))


def confined_argv(argv: Sequence[str], wire: Mapping[str, Any]) -> list[str]:
    """Prefix ``argv`` when the wire says the process itself is confined."""
    mode = wire.get("mode")
    if mode in {"off", "exempt"}:
        return list(argv)
    if mode != "enforced":
        _fail("shell confinement mode is not recognized")
    prefix = wire.get("prefix")
    if not _absolute_prefix(prefix):
        _fail("shell confinement prefix is missing")
    return [*prefix, *argv]


def _fail(message: str) -> None:
    # Imported lazily: the sdk package imports this module while it is loading.
    from .dsh_sdk.errors import ProcessFailed

    raise ProcessFailed(message)


def _invoke(prepare: Any, known: dict[str, Any]) -> Any:
    signature = inspect.signature(prepare)
    bound: dict[str, Any] = {}
    for name, param in signature.parameters.items():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            raise ValueError("prepare_dsh_shell does not accept the DSH arguments")
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            bound.update({key: value for key, value in known.items() if key not in bound})
            continue
        if name in known:
            bound[name] = known[name]
        elif param.default is inspect.Parameter.empty:
            raise ValueError("prepare_dsh_shell requires an argument this session does not have")
    return prepare(**bound)


def _wire(prepared: Any) -> dict[str, Any]:
    body = prepared if isinstance(prepared, Mapping) else {
        "mode": getattr(prepared, "mode", None),
        "mechanism": getattr(prepared, "mechanism", None),
        "prefix": getattr(prepared, "prefix", None),
        "deny_paths": getattr(prepared, "deny_paths", None),
    }
    mode = body.get("mode")
    if mode == "off":
        return {"mode": "off"}
    deny_paths = [str(item) for item in body.get("deny_paths") or []]
    if mode == "exempt":
        return {"mode": "exempt", "deny_paths": deny_paths}
    if mode != "enforced":
        raise ValueError("runner confinement mode is not recognized")
    mechanism = body.get("mechanism")
    prefix = body.get("prefix")
    if mechanism not in _MECHANISMS or not _absolute_prefix(prefix):
        raise ValueError("runner confinement prefix is missing")
    return {"mode": "enforced", "mechanism": mechanism, "prefix": list(prefix), "deny_paths": deny_paths}


def _absolute_prefix(prefix: Any) -> bool:
    return (isinstance(prefix, list) and bool(prefix) and all(isinstance(item, str) for item in prefix)
            and Path(prefix[0]).is_absolute())
