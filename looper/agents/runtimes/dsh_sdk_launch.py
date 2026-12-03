"""The launch plan of a DSH Worker on the ``sdk`` entry that loads Agent Profile plugins.

What a transport calls: ``plan_launch`` is a function of the profile's engine options, the registered plugin store and
the composition (``dsh_sdk_composition``). It verifies every plugin, composes the patch, builds a fresh per-launch DSH
home that references the stored plugin trees read-only, and returns the launch manifest. It starts no model process:
the one process it may run is the engine's ``init_profile`` (``dsh --dump-config``), which the caller supplies, and
only the opt-in installed-DSH test passes the real one. Any refusal comes before anything the plugins could run.

``launch_problem`` is the same set of checks as a reason, for the places that must fail closed before a launch (the
Worker's, once its profile is resolved): it is also where a profile with plugins that would take the old runner is
stopped, because only the sdk entry loads plugins.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .. import dsh_plugins, engine_options
from ..engine_options import EngineOptions, PluginRef, PluginRefusal
from . import dsh_sdk_composition as sdk

log = logging.getLogger(__name__)

# Whether a Worker's launch takes the sdk entry: false until the sdk Worker adapter is installed (``open_entry``,
# called by ``dsh_sdk.worker.install_worker`` and undone when the manager closes), so with the entry off a profile
# with plugins cannot run anywhere.
sdk_entry_enabled: Callable[[], bool] = lambda: False


def open_entry() -> Callable[[], bool]:
    """The sdk Worker adapter is installed: Workers with plugins take the sdk entry. Returns the previous hook, for
    ``restore_entry`` when the adapter is removed."""
    global sdk_entry_enabled
    previous, sdk_entry_enabled = sdk_entry_enabled, lambda: True
    return previous


def restore_entry(previous: Callable[[], bool]) -> None:
    global sdk_entry_enabled
    sdk_entry_enabled = previous


class PluginLaunchRefused(sdk.CompositionRefused):
    """The launch plan was refused; ``code`` is the stable reason and nothing was started."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _refused(exc: PluginRefusal) -> PluginLaunchRefused:
    return PluginLaunchRefused(exc.code, str(exc))


async def launch_problem(profile: Any, role: str, *, room_on: bool) -> str | None:
    """Why a launch of ``profile`` as ``role`` cannot load its plugins (the same checks, again, at launch: old data
    and imports reach here too); None when it has none or can. Fail closed: a profile that has plugins runs only
    where they load."""
    options: EngineOptions = getattr(profile, "engine_options", engine_options.NONE)
    if not options:
        return None
    from .. import dsh_plugin_switch

    try:
        if options.unreadable is not None:
            raise PluginRefusal("unreadable", f"Agent Profile {profile.name!r}: {options.unreadable}")
        engine_options.check_runtime(options, profile.runtime.type, profile.runtime.name)
        engine_options.check_role(options, profile.name, role)
        if role in engine_options.STRIPPED_ROLES:
            return None
        engine_options.check_room(options, profile.name, room_on)
    except PluginRefusal as exc:
        return str(exc)
    if not await dsh_plugin_switch.enabled():
        return (f"Agent Profile {profile.name!r} loads DSH plugins, which are experimental and off: an operator "
                "turns them on with the dsh_plugins switch")
    if not sdk_entry_enabled():
        return (f"Agent Profile {profile.name!r} loads DSH plugins, which only the DSH sdk entry loads, and that "
                "entry is not enabled")
    return None


# --- verification --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedPlugin:
    ref: PluginRef
    tree: Path
    tools: tuple[str, ...]  # the tools it registered when it was registered, exactly


def verify(options: EngineOptions, runtime_root: Path) -> tuple[VerifiedPlugin, ...]:
    """Every plugin of ``options`` against the store: registered, the recorded version, a selected version exists,
    the installed tree still hashes to the fingerprint and the version is for the DSH this release runs. Any
    mismatch, missing or unselected version refuses the whole launch."""
    verified = []
    for ref in options.dsh_plugins:
        try:
            entry = dsh_plugins.Registry(runtime_root).get(ref.name)
            version = next((v for v in entry["versions"] if v["fingerprint"] == ref.fingerprint), None)
            if version is None:
                raise dsh_plugins.PluginError("not_found", f"{ref.name} has no registered version with that fingerprint")
            if entry.get("selected") is None:
                raise dsh_plugins.PluginError("unselected", f"{ref.name} has no selected version")
            if version["version"] != ref.version:
                raise dsh_plugins.PluginError("version_mismatch", f"{ref.name} is registered as version "
                                              f"{version['version']}, the profile names {ref.version}")
            if not dsh_plugins.satisfies(dsh_plugins.SUPPORTED_DSH, version.get("engines_dsh", "")):
                raise dsh_plugins.PluginError("engine_mismatch", f"{ref.name} is not for DSH {dsh_plugins.SUPPORTED_DSH}")
            tree = dsh_plugins.verify_registered(runtime_root, ref.name, ref.fingerprint)
        except dsh_plugins.PluginError as exc:
            raise PluginLaunchRefused(exc.code, f"DSH plugin {ref.name}: {exc}") from None
        verified.append(VerifiedPlugin(ref, tree, tuple(version.get("tools", ()))))
    return tuple(verified)


def _entries(plugin: VerifiedPlugin) -> list[tuple[str, Path]]:
    """The top-level packages of a stored tree's ``node_modules`` as ``(name, path)``: ``@scope/name`` for a scoped
    one. The package manager's own bookkeeping entries are not packages."""
    source = plugin.tree / "node_modules"
    if not source.is_dir():
        raise PluginLaunchRefused("tree_invalid", f"the stored files of {plugin.ref.name} have no node_modules")
    found = []
    for entry in sorted(source.iterdir()):
        if entry.name in (".bin", ".modules.yaml", ".pnpm"):
            continue
        if entry.name.startswith("@") and entry.is_dir() and not entry.is_symlink():
            found += [(f"{entry.name}/{child.name}", child) for child in sorted(entry.iterdir())]
        else:
            found.append((entry.name, entry))
    return found


def check_no_overlap(plugins: Sequence[VerifiedPlugin]) -> None:
    """Two plugins may not both bring the same package name, even the same version: nothing is merged."""
    taken: dict[str, str] = {}
    for plugin in plugins:
        for name, _ in _entries(plugin):
            if name in taken:
                raise PluginLaunchRefused("dependency_conflict", f"{plugin.ref.name} and {taken[name]} both bring "
                                          f"{name}; register them so they do not share a package name")
            taken[name] = plugin.ref.name


def place_trees(plugins: Sequence[VerifiedPlugin], profile_dir: Path) -> None:
    """Reference the plugin trees read-only from the store in a launch's fresh profile directory: each top-level
    package of every tree's ``node_modules`` becomes a symlink to the stored one."""
    check_no_overlap(plugins)
    modules = profile_dir / "node_modules"
    modules.mkdir(exist_ok=True)
    for plugin in plugins:
        for name, source in _entries(plugin):
            target = modules / name
            target.parent.mkdir(exist_ok=True)
            os.symlink(source, target)


# --- the plan ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchPlan:
    composition: sdk.SdkComposition
    manifest: Mapping[str, Any]
    plugins: tuple[VerifiedPlugin, ...] = field(repr=False, default=())

    @property
    def argv_profile(self) -> str:
        return self.composition.profile


def manifest(composition: sdk.SdkComposition, plugins: Sequence[VerifiedPlugin]) -> dict[str, Any]:
    """The launch manifest: what ran, by name, version, fingerprint and hash, never the configuration itself."""
    return {
        "role": "worker",
        "dsh_plugins": [{
            "id": item.ref.id, "name": item.ref.name, "version": item.ref.version,
            "fingerprint": item.ref.fingerprint, "config_sha256": item.ref.config_sha256,
            "launch_fingerprint": dsh_plugins.launch_fingerprint(item.ref.fingerprint, item.ref.config),
            "tools": list(item.tools),
        } for item in plugins],
        "tools": list(composition.tools),
        "patch_sha256": composition.patch_sha256,
        "looper_plugins_fingerprint": composition.plugin_fingerprint,
    }


def plan_launch(*, profile: Any, role: str, runtime_root: Path, switch_on: bool, room_on: bool,
                engine: dsh_plugins.Engine, **compose: Any) -> LaunchPlan:
    """The launch plan of a Worker with plugins, or ``PluginLaunchRefused``.

    ``compose`` is ``dsh_sdk_composition.compose``'s own arguments (root, route, model, base_url, workspace,
    inherited, ...). The order is fixed: checks, verification of every plugin, the composition (which writes the
    patch), the fresh DSH profile with the plugin trees placed in it, and one more verification of every tree right
    before the plan is returned (the caller starts the process from it)."""
    options: EngineOptions = getattr(profile, "engine_options", engine_options.NONE)
    try:
        if options.unreadable is not None:
            raise PluginRefusal("unreadable", options.unreadable)
        engine_options.check_runtime(options, profile.runtime.type, profile.runtime.name)
        engine_options.check_role(options, profile.name, role)
        if role != engine_options.WORKER:
            raise PluginRefusal("role", f"a {role} launch does not load DSH plugins; use ``strip`` first")
        engine_options.check_room(options, profile.name, room_on)
    except PluginRefusal as exc:
        raise _refused(exc) from None
    if not options.dsh_plugins:
        raise PluginLaunchRefused("no_plugins", "the profile loads no DSH plugin: compose a plain sdk launch")
    if not switch_on:
        raise PluginLaunchRefused("switch_off", "DSH plugins on an Agent Profile are experimental and off")
    verified = verify(options, runtime_root)
    check_no_overlap(verified)
    tools = tuple(sorted({tool for item in verified for tool in item.tools}))
    inserts = tuple({"id": item.ref.id, "name": item.ref.name, "config": dict(item.ref.config)} for item in verified)
    composition = sdk.compose(role=role, plugins=inserts, plugin_tools=tools, **compose)
    composition = replace(composition, profile=dsh_plugins.PROFILE)
    dsh_home = composition.layout.root / "dsh"
    profile_dir = engine.init_profile(dsh_home, dsh_plugins.PROFILE)
    place_trees(verified, profile_dir)
    # The trees are read-only and sealed, but a launch trusts the hash and not the permissions: check once more.
    verify(options, runtime_root)
    return LaunchPlan(composition, manifest(composition, verified), verified)


def manifest_text(plan: LaunchPlan) -> str:
    return json.dumps(plan.manifest, sort_keys=True, ensure_ascii=False)


def manifest_sha256(plan: LaunchPlan) -> str:
    return hashlib.sha256(manifest_text(plan).encode()).hexdigest()
