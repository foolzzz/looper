"""An Agent Profile's engine options: what only one runtime understands, as a typed record.

Today the one option is ``dsh_plugins``: the local DSH plugins a Worker on the DSH ``sdk`` entry loads. It is
experimental and off by default (``dsh_plugin_switch``). Every entry is ``{id, name, version, fingerprint, config}``:

- ``name`` is the registered package (``dsh_plugins.Registry``), ``version`` and ``fingerprint`` pin one registered
  version of it (the fingerprint of the installed plugin tree), ``id`` is the entry's id in the launch patch, and
  ``config`` is the plugin's own configuration (part of the launch fingerprint and the launch manifest).
- Saving does not check that the version is still registered (a plugin may be unregistered or replaced later); the
  launch does, and refuses (``dsh_sdk_launch``).

A row that never had the field reads as no options. The stored form of no options is ``{}``, so a profile without
plugins is stored and exported exactly as before.

Two checks live here because the Profile, the settings layers, the configuration import and the launch all need
the same answer: which runtime accepts plugins (``check_runtime``) and which role may run a profile that has them
(``check_role``, the Worker only; the explorer and an agent room consult use the writable role's profile and get it
without the plugins, ``stripped``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from . import dsh_plugins

OPTION = "dsh_plugins"
SWITCH_KEY = "dsh.plugins.enabled"
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
VERSION_MAX_CHARS = 64
MAX_PLUGINS = 8
CONFIG_MAX_BYTES = 16 * 1024
SHORT_FINGERPRINT = 12
WORKER = "worker"
# Roles whose launch takes the writable role's profile and leaves the plugins out (with an audit line), not refuses.
STRIPPED_ROLES = frozenset({"explorer"})
# Ids the launch patch already uses for Looper's own configuration and plugins: a user plugin may not take one.
RESERVED_IDS = frozenset({
    "agent-default-model", "llm-deepseek", "sandbox-policy", "approval", "compaction-basic",
    "system-prompt", "looper-dsh-guard", "looper-dsh-bash", "looper-dsh-gateway", "looper-dsh-platform",
    "looper-dsh-timeouts", "looper-dsh-steer",
    "looper-registered-plugin",
})
MASK = "***"


class PluginRefusal(ValueError):
    """The profile's plugins cannot be saved or launched as they are. ``code`` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PluginRef:
    id: str
    name: str
    version: str
    fingerprint: str
    config: Mapping[str, Any] = field(default_factory=dict, hash=False)

    @property
    def config_sha256(self) -> str:
        return dsh_plugins.config_digest(self.config)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "version": self.version, "fingerprint": self.fingerprint,
                "config": json.loads(json.dumps(dict(self.config)))}

    def view(self) -> dict[str, Any]:
        """What a read shows: names, versions and a short fingerprint, never the configuration."""
        return {"id": self.id, "name": self.name, "version": self.version,
                "fingerprint": self.fingerprint[:SHORT_FINGERPRINT], "config_sha256": self.config_sha256[:SHORT_FINGERPRINT]}

    def export(self) -> dict[str, Any]:
        """What a configuration export carries: the configuration masked, and its hash."""
        return {"id": self.id, "name": self.name, "version": self.version, "fingerprint": self.fingerprint,
                "config": dsh_plugins.mask_config(self.config), "config_sha256": self.config_sha256}


def _text(value: Any, what: str, pattern: re.Pattern[str] | None = None, limit: int = 200) -> str:
    if not isinstance(value, str) or not value or len(value) > limit or "\x00" in value:
        raise PluginRefusal("invalid", f"a DSH plugin entry needs a {what}")
    if pattern is not None and not pattern.match(value):
        raise PluginRefusal("invalid", f"{what} {value[:40]!r} is not valid")
    return value


def _ref(raw: Any) -> PluginRef:
    if not isinstance(raw, Mapping):
        raise PluginRefusal("invalid", "each DSH plugin must be an object with id, name, version, fingerprint, config")
    unknown = sorted(set(raw) - {"id", "name", "version", "fingerprint", "config"})
    if unknown:
        raise PluginRefusal("invalid", f"unknown DSH plugin field {unknown[0]!r}")
    name = _text(raw.get("name"), "name", dsh_plugins.NAME_PATTERN)
    if any(name.startswith(scope) for scope in dsh_plugins.RESERVED_SCOPES):
        raise PluginRefusal("reserved", f"{name} is a built-in or Looper-shipped plugin, not a registered one")
    ident = _text(raw.get("id"), "id", ID_PATTERN, 64)
    if ident in RESERVED_IDS:
        raise PluginRefusal("reserved", f"the plugin id {ident!r} is used by Looper's own launch configuration")
    fingerprint = raw.get("fingerprint")
    if not isinstance(fingerprint, str) or not dsh_plugins.FINGERPRINT_PATTERN.match(fingerprint):
        raise PluginRefusal("invalid", "a DSH plugin entry needs the fingerprint of a registered version")
    config = raw.get("config", {})
    if not isinstance(config, Mapping):
        raise PluginRefusal("invalid", "a DSH plugin's config must be an object")
    try:
        text = json.dumps(config, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise PluginRefusal("invalid", "a DSH plugin's config must be plain JSON") from None
    if len(text.encode()) > CONFIG_MAX_BYTES:
        raise PluginRefusal("invalid", f"a DSH plugin's config is at most {CONFIG_MAX_BYTES} bytes")
    return PluginRef(ident, name, _text(raw.get("version"), "version", None, VERSION_MAX_CHARS), fingerprint,
                     json.loads(text))


@dataclass(frozen=True)
class EngineOptions:
    dsh_plugins: tuple[PluginRef, ...] = ()
    # Set when a stored value could not be read: the profile then reads as having no plugins, and every launch of
    # it is refused with this text (fail closed) until an operator saves it again.
    unreadable: str | None = field(default=None, compare=False)

    def __bool__(self) -> bool:
        return bool(self.dsh_plugins) or self.unreadable is not None

    @classmethod
    def parse(cls, raw: Any) -> EngineOptions:
        """Typed options from a request or an import. Raises ``PluginRefusal``."""
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise PluginRefusal("invalid", "engine_options must be an object")
        unknown = sorted(set(raw) - {OPTION})
        if unknown:
            raise PluginRefusal("invalid", f"unknown engine option {unknown[0]!r}")
        entries = raw.get(OPTION, [])
        if not isinstance(entries, (list, tuple)):
            raise PluginRefusal("invalid", f"{OPTION} must be a list")
        if len(entries) > MAX_PLUGINS:
            raise PluginRefusal("invalid", f"a profile loads at most {MAX_PLUGINS} DSH plugins")
        refs = tuple(_ref(entry) for entry in entries)
        for key in ("id", "name"):
            values = [getattr(ref, key) for ref in refs]
            if len(set(values)) != len(values):
                raise PluginRefusal("invalid", f"a plugin {key} may appear only once in a profile")
        return cls(refs)

    @classmethod
    def stored(cls, raw: Any) -> EngineOptions:
        """The options of a stored row. A row without the field reads as none; one that cannot be read (damaged
        by hand) reads as ``unreadable`` instead of failing every listing that includes it."""
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return cls(unreadable="the stored engine options are not valid JSON")
        if raw is None or raw == {}:
            return cls()
        try:
            return cls.parse(raw)
        except PluginRefusal as exc:
            return cls(unreadable=f"the stored engine options cannot be read: {exc}")

    def to_dict(self) -> dict[str, Any]:
        """The stored form: ``{}`` for none, so a profile without plugins is stored as before."""
        return {OPTION: [ref.to_dict() for ref in self.dsh_plugins]} if self.dsh_plugins else {}

    def view(self) -> dict[str, Any]:
        """The read-only display: plugin names, versions and short fingerprints."""
        return {OPTION: [ref.view() for ref in self.dsh_plugins],
                **({"unreadable": self.unreadable} if self.unreadable is not None else {})}

    def export(self) -> dict[str, Any]:
        return {OPTION: [ref.export() for ref in self.dsh_plugins]} if self.dsh_plugins else {}

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()


NONE = EngineOptions()


def check_runtime(options: EngineOptions, runtime_type: str, runtime_label: str | None = None) -> None:
    """Plugins are accepted only by a runtime that declares plugin support (the DSH runtime)."""
    if not options.dsh_plugins:
        return
    from . import runtimes

    adapter = runtimes.ADAPTERS.get(runtime_type)
    if adapter is None or not getattr(adapter, "supports_plugins", False):
        raise PluginRefusal("unsupported_runtime",
                            f"DSH plugins are supported only by the DSH runtime, not {runtime_label or runtime_type!r}: "
                            "remove the plugins or choose a DSH runtime")


def check_role(options: EngineOptions, profile_name: str, role: str) -> None:
    """Refuse a role other than the Worker (the Planner, Reviewer, Manager and every tool-less role) for a profile
    that has plugins. The explorer is not refused: its launch drops the plugins (``strip``)."""
    if not options.dsh_plugins or role == WORKER or role in STRIPPED_ROLES:
        return
    raise PluginRefusal(
        "role", f"Agent Profile {profile_name!r} loads DSH plugins, which only a Worker may run: the {role} would "
        f"run with plugin code in its process; give the {role} another profile, or remove the plugins")


def check_room(options: EngineOptions, profile_name: str, room_on: bool) -> None:
    """A Worker on the sdk entry has no agent room tools: a task with the room on cannot take that path."""
    if options.dsh_plugins and room_on:
        raise PluginRefusal(
            "room", f"Agent Profile {profile_name!r} loads DSH plugins, which run on the DSH sdk entry; that entry "
            "has no agent room, and this task has it on: turn the project's agent room off or use another profile")


def strip(options: EngineOptions) -> EngineOptions:
    """The options a launch without plugins (explorer, consult) uses."""
    return replace(options, dsh_plugins=())


def audit_line(profile_name: str, role: str, options: EngineOptions) -> str:
    names = ", ".join(f"{ref.name}@{ref.version}" for ref in options.dsh_plugins)
    return f"Agent Profile {profile_name!r} loads DSH plugins ({names}); this {role} launch runs without them"
