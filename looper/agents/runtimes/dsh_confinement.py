"""DSH shell confinement on the host. The engine module owns the policy.

A bash session asks that module for a plan. The engine's default mode is off,
so the plan names no launcher and the process that runs stays the same. An
enforced plan uses the engine's own prefix. A prefix that is missing or not
absolute is a failure, and the process is not started.
"""

from __future__ import annotations

import inspect
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_MECHANISMS = {"macos-seatbelt", "linux-bwrap", "linux-bwrap-fs"}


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
    if prepare is not None:
        known = {
            "cwd": cwd,
            "add_dirs": list(add_dirs or []),
            "home": home,
            "runtime_root": runtime_root,
            "project_id": project_id,
            "role": role,
        }
        return _wire(_invoke(prepare, known))
    return _from_plan(
        process_confinement, cwd=cwd, add_dirs=add_dirs, home=home,
        runtime_root=runtime_root, role=role)


def _from_plan(
    process_confinement: Any, *, cwd: str, add_dirs: Sequence[str] | None, home: str | None,
    runtime_root: str | None, role: str | None,
) -> dict[str, Any]:
    """Build the wire from ``plan_for`` and ``wrap``. The stored mode is not read here.

    The engine's default mode is off, and it does not apply itself to a launch.
    A plan that is not off and not exempt, but also not applied, refuses the
    session instead of starting an unsandboxed shell.
    """
    work = Path(cwd)
    request = process_confinement.ConfinementRequest(
        mode=process_confinement.DEFAULT_MODE,
        runtime_root=Path(runtime_root) if runtime_root else work,
        work_dir=work,
        home=Path(home) if home else work,
        role=role or "worker",
        runtime_type="dsh",
        read_dirs=tuple(Path(item) for item in (add_dirs or ())),
    )
    plan = process_confinement.plan_for(request)
    if not plan.applied:
        if plan.reason is process_confinement.ConfinementReason.EXEMPT:
            return {"mode": "exempt", "deny_paths": []}
        if plan.reason is process_confinement.ConfinementReason.OK:
            return {"mode": "off"}
        _fail(plan.detail or plan.reason.value)
    # The plan carries the launcher, not the path list. The file guard uses the
    # same rules the profile was built from.
    rules = process_confinement._rules(request)
    if rules.reason is not process_confinement.ConfinementReason.OK:
        _fail(rules.detail or rules.reason.value)
    prefix = _resolve_prefix(list(process_confinement.wrap([], plan)))
    mechanism = plan.mechanism
    deny_paths = list(dict.fromkeys([rules.runtime_root, *rules.read_denies, *rules.unix_sockets]))
    if mechanism not in _MECHANISMS or not _absolute_prefix(prefix):
        _fail("shell confinement prefix is missing")
    return {"mode": "enforced", "mechanism": mechanism, "prefix": prefix, "deny_paths": deny_paths}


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


def _resolve_prefix(prefix: list[Any]) -> list[Any]:
    if not prefix or not isinstance(prefix[0], str):
        _fail("shell confinement prefix is missing")
    if Path(prefix[0]).is_absolute():
        return prefix
    found = shutil.which(prefix[0])
    if not found or not Path(found).is_absolute():
        _fail("shell confinement prefix is missing")
    return [found, *prefix[1:]]


def _absolute_prefix(prefix: Any) -> bool:
    return (isinstance(prefix, list) and bool(prefix) and all(isinstance(item, str) for item in prefix)
            and Path(prefix[0]).is_absolute())
