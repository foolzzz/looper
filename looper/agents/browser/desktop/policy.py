"""Desktop Mode C policy: browser three-way exclusion, denylist, app grants, and AX effect classification.

Security invariants enforced strictly in code (never from caller-claimed fields):
- Built-in browser bundle IDs are immutable and operator-appendable only (never removable).
  Browsers are refused on write/click/coordinate hit, excluded from AX ``observe`` (never
  reading web page AX trees), and excluded/masked from screenshots.
- Sensitive system and credential apps are always refused with ``forbidden``.
- App grants live in volatile in-memory session state (wiped on restart) with optional
  persistence into ``desktop_app_grants``: ``read`` is scoped per session; ``control`` is
  scoped per ``(session_id, bundle_id, turn_id)`` and revoked immediately when the turn ends.
- ``observation_id`` is server-generated and bound to ``(session_id, bundle_id, pid, window_id,
  elements_by_ref, snapshot_hash)``.
- ``ActionEffect`` is computed solely from AX element roles; ``AXSecureTextField`` values are
  always ``"[redacted]"``, their pixel rects are masked on screenshots, and typing into them
  requires explicit operator confirmation with redacted audit logging.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Protocol

REDACTED_VALUE = "[redacted]"

BUILTIN_BROWSER_BUNDLE_IDS: frozenset[str] = frozenset({
    "com.google.Chrome",
    "com.google.Chrome.canary",
    "org.chromium.Chromium",
    "com.apple.Safari",
    "com.apple.SafariTechnologyPreview",
    "org.mozilla.firefox",
    "com.microsoft.edgemac",
    "com.brave.Browser",
    "company.thebrowser.Browser",
    "com.operasoftware.Opera",
    "com.vivaldi.Vivaldi",
    "com.kagi.kagimacOS",
})

BUILTIN_FORBIDDEN_BUNDLE_IDS: frozenset[str] = frozenset({
    "com.apple.keychainaccess",
    "com.apple.Passwords",
    "com.apple.systempreferences",
    "com.apple.SystemSettings",
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.bitwarden.desktop",
    "com.apple.Terminal",
    "com.googlecode.iterm2",
    "com.microsoft.VSCode",
    "com.apple.dt.Xcode",
    "com.todesktop.230313mzl4w4u92",
    "com.jetbrains.intellij",
    "com.jetbrains.pycharm",
    "dev.zed.Zed",
})

BUILTIN_FORBIDDEN_BUNDLE_PREFIXES: tuple[str, ...] = (
    "com.jetbrains.",
)

ACTIVATE_ROLES: frozenset[str] = frozenset({
    "AXButton",
    "AXMenuItem",
    "AXCheckBox",
    "AXPopUpButton",
    "AXRadioButton",
    "AXMenuButton",
    "AXDisclosureTriangle",
    "AXSwitch",
    "AXTab",
    "AXLink",
    "AXSegmentedControl",
    "AXIncrementor",
})

INPUT_ROLES: frozenset[str] = frozenset({
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXSecureTextField",
})

SECURE_ROLES: frozenset[str] = frozenset({
    "AXSecureTextField",
})

SAFE_NAVIGATION_KEYS: frozenset[str] = frozenset({
    "Tab",
    "Escape",
    "ArrowUp",
    "ArrowDown",
    "ArrowLeft",
    "ArrowRight",
    "PageUp",
    "PageDown",
})

ALLOWED_PRESS_KEYS: frozenset[str] = SAFE_NAVIGATION_KEYS | frozenset({
    "Enter",
    "Return",
    "Space",
})

_KEY_SYMBOL_EXPANSIONS: tuple[tuple[str, str], ...] = (
    ("\u2318", " cmd "),  # ⌘
    ("\u2325", " alt "),  # ⌥
    ("\u2303", " ctrl "),  # ⌃
    ("\u21e7", " shift "),  # ⇧
    ("\u238b", " esc "),  # ⎋
)

_KEY_ALIASES: Mapping[str, str] = {
    "cmd": "cmd",
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "ctrl": "ctrl",
    "control": "ctrl",
    "ctl": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "shift": "shift",
    "esc": "esc",
    "escape": "esc",
    "del": "delete",
    "delete": "delete",
}

_KEY_SPLIT_RE = re.compile(r"[+\-,\s]+")

BLOCKED_KEY_COMBOS: frozenset[frozenset[str]] = frozenset({
    frozenset({"cmd", "q"}),  # Quit application (cmd+q / command+q / meta+q)
    frozenset({"ctrl", "cmd", "q"}),  # Lock screen (macOS)
    frozenset({"cmd", "alt", "esc"}),  # Force Quit dialog (cmd+alt+esc / cmd+option+esc)
    frozenset({"cmd", "shift", "q"}),  # Log out macOS session
    frozenset({"cmd", "alt", "shift", "q"}),  # Immediate log out without confirmation
    frozenset({"alt", "f4"}),  # Close window / quit app
    frozenset({"ctrl", "alt", "delete"}),  # System interrupt
    frozenset({"cmd", "ctrl", "eject"}),  # Reboot
    frozenset({"cmd", "alt", "eject"}),  # Sleep
    frozenset({"cmd", "ctrl", "power"}),  # Force restart
})


def _tokenize_key_combo(raw: str) -> list[str]:
    text = raw
    for symbol, replacement in _KEY_SYMBOL_EXPANSIONS:
        if symbol in text:
            text = text.replace(symbol, replacement)
    tokens: list[str] = []
    for part in _KEY_SPLIT_RE.split(text.strip().lower()):
        if not part:
            continue
        tokens.append(_KEY_ALIASES.get(part, part))
    return tokens


def normalize_key_combo(keys: str | Iterable[str] | None) -> frozenset[str] | None:
    """Normalize a key string or sequence into canonical lowercase key tokens, or ``None`` if malformed."""
    if keys is None:
        return frozenset()
    if isinstance(keys, str):
        return frozenset(_tokenize_key_combo(keys))
    if isinstance(keys, (bytes, bytearray, Mapping)):
        return None
    if isinstance(keys, Iterable):
        tokens: list[str] = []
        for item in keys:
            if not isinstance(item, str):
                return None
            tokens.extend(_tokenize_key_combo(item))
        return frozenset(tokens)
    return None


def is_blocked_key_combo(keys: str | Iterable[str] | None) -> bool:
    """Fail-closed check rejecting OS-destructive key combinations before reaching any desktop driver."""
    if keys is None:
        return False
    normalized = normalize_key_combo(keys)
    if normalized is None:
        return True
    if not normalized:
        return False
    return normalized in BLOCKED_KEY_COMBOS

VALID_GRANT_SCOPES: frozenset[str] = frozenset({"read", "control"})


class ActionEffect(StrEnum):
    """Code-computed action effect; never supplied by the model or RPC caller."""

    READ = "read"
    INPUT = "input"
    SUBMIT = "submit"
    ACTIVATE = "activate"


def normalize_bundle_id(bundle_id: str | None) -> str:
    if not isinstance(bundle_id, str):
        return ""
    return bundle_id.strip().lower()


def is_secure_element(role: str | None, *, subrole: str | None = None, is_secure: bool = False) -> bool:
    if is_secure:
        return True
    if isinstance(role, str) and role in SECURE_ROLES:
        return True
    if isinstance(subrole, str) and subrole in SECURE_ROLES:
        return True
    return False


def classify_ax_effect(
    role: str | None,
    action: str,
    *,
    subrole: str | None = None,
    is_secure: bool = False,
    key: str | None = None,
    in_form: bool = False,
) -> ActionEffect:
    """Compute ``ActionEffect`` strictly from AX facts and action kind."""
    secure = is_secure_element(role, subrole=subrole, is_secure=is_secure)
    act = action.strip().lower() if isinstance(action, str) else ""

    if act == "coordinate_click":
        return ActionEffect.ACTIVATE
    if act == "select":
        return ActionEffect.ACTIVATE
    if act == "press":
        if not isinstance(key, str) or key not in ALLOWED_PRESS_KEYS:
            return ActionEffect.ACTIVATE
        # Never downgrade press on an activating/interactive control to READ.
        if isinstance(role, str) and role in ACTIVATE_ROLES:
            return ActionEffect.ACTIVATE
        if key in SAFE_NAVIGATION_KEYS:
            return ActionEffect.READ
        if key in {"Enter", "Return"}:
            return ActionEffect.SUBMIT if (in_form or role in INPUT_ROLES) else ActionEffect.ACTIVATE
        return ActionEffect.ACTIVATE

    if secure:
        return ActionEffect.INPUT
    if isinstance(role, str) and role in ACTIVATE_ROLES:
        return ActionEffect.ACTIVATE
    if isinstance(role, str) and role in INPUT_ROLES:
        return ActionEffect.INPUT
    # Fail closed: unknown or missing roles always classify as activate (confirm required).
    return ActionEffect.ACTIVATE


def requires_operator_confirmation(
    effect: ActionEffect,
    *,
    is_secure: bool = False,
    allow_foreground: bool = False,
    coordinate_fallback: bool = False,
) -> bool:
    """Whether an action MUST have explicit operator confirmation before execution."""
    if effect in {ActionEffect.ACTIVATE, ActionEffect.SUBMIT}:
        return True
    if is_secure or allow_foreground or coordinate_fallback:
        return True
    return False


@dataclass(frozen=True)
class ObservedElement:
    ref: str
    role: str
    title: str = ""
    description: str = ""
    value: str | None = None
    is_secure: bool = False
    subrole: str | None = None
    bounds: dict[str, float] | None = None
    enabled: bool = True
    in_form: bool = False

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any]) -> ObservedElement:
        ref = str(raw.get("ref") or "").strip()
        role = str(raw.get("role") or "AXUnknown").strip()
        subrole = raw.get("subrole")
        subrole_str = str(subrole).strip() if isinstance(subrole, str) and subrole.strip() else None
        secure = is_secure_element(role, subrole=subrole_str, is_secure=bool(raw.get("is_secure", False)))
        raw_value = raw.get("value")
        if secure:
            value: str | None = REDACTED_VALUE
        elif raw_value is None:
            value = None
        else:
            value = str(raw_value)
        bounds = _normalize_rect(raw.get("bounds"))
        return cls(
            ref=ref,
            role=role,
            title=str(raw.get("title") or ""),
            description=str(raw.get("description") or ""),
            value=value,
            is_secure=secure,
            subrole=subrole_str,
            bounds=bounds,
            enabled=bool(raw.get("enabled", True)),
            in_form=bool(raw.get("in_form", False)),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ref": self.ref,
            "role": self.role,
            "title": self.title,
            "description": self.description,
            "value": REDACTED_VALUE if self.is_secure else self.value,
            "is_secure": self.is_secure,
            "enabled": self.enabled,
        }
        if self.subrole is not None:
            payload["subrole"] = self.subrole
        if self.bounds is not None:
            payload["bounds"] = dict(self.bounds)
        if self.in_form:
            payload["in_form"] = True
        return payload


def _normalize_rect(raw: Any) -> dict[str, float] | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        x = float(raw["x"])
        y = float(raw["y"])
        width = float(raw["width"])
        height = float(raw["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return {"x": x, "y": y, "width": width, "height": height}


@dataclass(frozen=True)
class ObservationRecord:
    """Server-generated observation bound to a specific session, app, process, window, and snapshot."""

    observation_id: str
    session_id: str
    bundle_id: str
    pid: int
    window_id: int
    title: str
    elements_by_ref: Mapping[str, ObservedElement]
    snapshot_hash: str
    secure_rects: tuple[dict[str, float], ...]
    created_at: float
    expires_at: float


@dataclass
class PendingConfirmation:
    """Server-side confirmation bound to an exact observation and action parameters."""

    confirmation_id: str
    session_id: str
    observation_id: str
    binding_hash: str
    effect: ActionEffect
    bundle_id: str
    window_id: int
    ref: str | None
    role: str | None
    is_secure: bool
    requires_foreground: bool
    created_at: float
    expires_at: float
    confirmed: bool = False
    consumed: bool = False


class GrantStore(Protocol):
    """Optional persistence backend for ``desktop_app_grants``."""

    def record_grant(
        self,
        session_id: str,
        bundle_id: str,
        scope: str,
        turn_id: str | None,
        granted_at: datetime,
    ) -> None: ...

    def record_revoke(
        self,
        session_id: str,
        bundle_id: str | None,
        scope: str | None,
        revoked_at: datetime,
    ) -> None: ...


@dataclass
class MemoryGrantStore:
    """In-memory spy/stub grant store matching the ``desktop_app_grants`` schema."""

    rows: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)

    def record_grant(
        self,
        session_id: str,
        bundle_id: str,
        scope: str,
        turn_id: str | None,
        granted_at: datetime,
    ) -> None:
        norm = normalize_bundle_id(bundle_id)
        self.rows[(session_id, norm, scope)] = {
            "session_id": session_id,
            "bundle_id": norm,
            "scope": scope,
            "turn_id": turn_id if scope == "control" else None,
            "granted_at": granted_at,
            "revoked_at": None,
        }

    def record_revoke(
        self,
        session_id: str,
        bundle_id: str | None,
        scope: str | None,
        revoked_at: datetime,
    ) -> None:
        norm_target = normalize_bundle_id(bundle_id) if bundle_id is not None else None
        for (sid, bid, sc), row in self.rows.items():
            if sid != session_id:
                continue
            if norm_target is not None and normalize_bundle_id(bid) != norm_target:
                continue
            if scope is not None and sc != scope:
                continue
            if row["revoked_at"] is None:
                row["revoked_at"] = revoked_at


async def persist_grant_pg(
    conn: Any,
    *,
    db_session_id: int,
    bundle_id: str,
    scope: str,
    turn_id: str | None = None,
    granted_at: datetime | None = None,
) -> None:
    """Upsert a row into the PostgreSQL ``desktop_app_grants`` table (normalized lowercase bundle_id)."""
    if scope not in VALID_GRANT_SCOPES:
        raise ValueError(f"invalid grant scope: {scope!r}")
    norm_bundle = normalize_bundle_id(bundle_id)
    if not norm_bundle:
        raise ValueError("bundle_id is required")
    ts = granted_at or datetime.now(timezone.utc)
    await conn.execute(
        "INSERT INTO desktop_app_grants (session_id, bundle_id, scope, turn_id, granted_at, revoked_at) "
        "VALUES ($1, $2, $3, $4, $5, NULL) "
        "ON CONFLICT (session_id, bundle_id, scope) DO UPDATE "
        "SET turn_id = EXCLUDED.turn_id, granted_at = EXCLUDED.granted_at, revoked_at = NULL",
        db_session_id,
        norm_bundle,
        scope,
        turn_id if scope == "control" else None,
        ts,
    )


async def revoke_grants_pg(
    conn: Any,
    *,
    db_session_id: int,
    bundle_id: str | None = None,
    scope: str | None = None,
    revoked_at: datetime | None = None,
) -> None:
    """Mark matching rows in PostgreSQL ``desktop_app_grants`` as revoked."""
    ts = revoked_at or datetime.now(timezone.utc)
    norm_bundle = normalize_bundle_id(bundle_id) if bundle_id is not None else None
    if norm_bundle is not None and scope is not None:
        await conn.execute(
            "UPDATE desktop_app_grants SET revoked_at = $1 "
            "WHERE session_id = $2 AND LOWER(bundle_id) = $3 AND scope = $4 AND revoked_at IS NULL",
            ts,
            db_session_id,
            norm_bundle,
            scope,
        )
    elif norm_bundle is not None:
        await conn.execute(
            "UPDATE desktop_app_grants SET revoked_at = $1 "
            "WHERE session_id = $2 AND LOWER(bundle_id) = $3 AND revoked_at IS NULL",
            ts,
            db_session_id,
            norm_bundle,
        )
    elif scope is not None:
        await conn.execute(
            "UPDATE desktop_app_grants SET revoked_at = $1 "
            "WHERE session_id = $2 AND scope = $3 AND revoked_at IS NULL",
            ts,
            db_session_id,
            scope,
        )
    else:
        await conn.execute(
            "UPDATE desktop_app_grants SET revoked_at = $1 "
            "WHERE session_id = $2 AND revoked_at IS NULL",
            ts,
            db_session_id,
        )


def compute_snapshot_hash(
    *,
    bundle_id: str,
    pid: int,
    window_id: int,
    elements: Iterable[ObservedElement],
) -> str:
    canonical = {
        "bundle_id": normalize_bundle_id(bundle_id),
        "pid": pid,
        "window_id": window_id,
        "elements": [el.to_dict() for el in elements],
    }
    raw = json.dumps(canonical, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def compute_action_binding_hash(
    *,
    session_id: str,
    observation_id: str,
    snapshot_hash: str,
    bundle_id: str,
    window_id: int,
    action: str,
    ref: str | None,
    params: Mapping[str, Any],
    allow_foreground: bool,
) -> str:
    payload = {
        "session_id": session_id,
        "observation_id": observation_id,
        "snapshot_hash": snapshot_hash,
        "bundle_id": normalize_bundle_id(bundle_id),
        "window_id": window_id,
        "action": action,
        "ref": ref,
        "params": dict(params),
        "allow_foreground": bool(allow_foreground),
    }
    raw = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


class DesktopPolicy:
    """In-memory desktop policy engine (volatile across service restarts per RFC section 5)."""

    def __init__(
        self,
        *,
        extra_browser_bundle_ids: Iterable[str] = (),
        extra_forbidden_bundle_ids: Iterable[str] = (),
        grant_store: GrantStore | None = None,
        clock: Callable[[], float] | None = None,
        observation_ttl_s: float = 120.0,
        confirmation_ttl_s: float = 120.0,
    ) -> None:
        self._browser_bundles: frozenset[str] = frozenset(
            normalize_bundle_id(item)
            for item in (*BUILTIN_BROWSER_BUNDLE_IDS, *extra_browser_bundle_ids)
            if normalize_bundle_id(item)
        )
        self._forbidden_bundles: frozenset[str] = frozenset(
            normalize_bundle_id(item)
            for item in (*BUILTIN_FORBIDDEN_BUNDLE_IDS, *extra_forbidden_bundle_ids)
            if normalize_bundle_id(item)
        )
        self._grant_store = grant_store
        self._clock = time.monotonic if clock is None else clock
        self._observation_ttl_s = observation_ttl_s
        self._confirmation_ttl_s = confirmation_ttl_s
        self._lock = threading.Lock()
        self._read_grants: dict[str, set[str]] = {}
        self._control_grants: dict[str, dict[str, str]] = {}
        self._observations: dict[str, ObservationRecord] = {}
        self._confirmations: dict[str, PendingConfirmation] = {}

    @property
    def browser_bundle_ids(self) -> frozenset[str]:
        return self._browser_bundles

    @property
    def forbidden_bundle_ids(self) -> frozenset[str]:
        return self._forbidden_bundles

    def is_browser_bundle(self, bundle_id: str | None) -> bool:
        norm = normalize_bundle_id(bundle_id)
        return bool(norm) and norm in self._browser_bundles

    def is_forbidden_bundle(self, bundle_id: str | None) -> bool:
        norm = normalize_bundle_id(bundle_id)
        if not norm:
            return False
        if norm in self._forbidden_bundles:
            return True
        return any(norm.startswith(prefix) for prefix in BUILTIN_FORBIDDEN_BUNDLE_PREFIXES)

    def check_bundle_access(self, bundle_id: str | None) -> str | None:
        """Return ``'browser_app'`` or ``'forbidden'`` if disallowed, else ``None``."""
        norm = normalize_bundle_id(bundle_id)
        if not norm:
            return "forbidden"
        if norm in self._browser_bundles:
            return "browser_app"
        if self.is_forbidden_bundle(norm):
            return "forbidden"
        return None

    def grant(
        self,
        session_id: str,
        bundle_id: str,
        scope: str,
        *,
        turn_id: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Grant ``read`` (session-scoped) or ``control`` (turn-scoped) for ``bundle_id``."""
        denied = self.check_bundle_access(bundle_id)
        if denied is not None:
            return denied, {"bundle_id": bundle_id, "reason": denied}
        if scope not in VALID_GRANT_SCOPES:
            return "forbidden", {"bundle_id": bundle_id, "reason": "invalid_scope"}
        if scope == "control":
            if not isinstance(turn_id, str) or not turn_id.strip():
                return "forbidden", {"bundle_id": bundle_id, "reason": "turn_id_required"}
            bound_turn: str | None = turn_id.strip()
        else:
            bound_turn = None

        norm = normalize_bundle_id(bundle_id)
        now_utc = datetime.now(timezone.utc)
        with self._lock:
            if scope == "read":
                self._read_grants.setdefault(session_id, set()).add(norm)
            else:
                assert bound_turn is not None
                self._control_grants.setdefault(session_id, {})[norm] = bound_turn
            if self._grant_store is not None:
                self._grant_store.record_grant(session_id, norm, scope, bound_turn, now_utc)
        return "ok", {
            "bundle_id": bundle_id,
            "scope": scope,
            "turn_id": bound_turn,
            "granted": True,
        }

    def has_read_grant(self, session_id: str, bundle_id: str) -> bool:
        if self.check_bundle_access(bundle_id) is not None:
            return False
        norm = normalize_bundle_id(bundle_id)
        with self._lock:
            return norm in self._read_grants.get(session_id, set())

    def has_control_grant(self, session_id: str, bundle_id: str, turn_id: str | None) -> bool:
        if self.check_bundle_access(bundle_id) is not None:
            return False
        if not isinstance(turn_id, str) or not turn_id.strip():
            return False
        norm = normalize_bundle_id(bundle_id)
        with self._lock:
            granted_turn = self._control_grants.get(session_id, {}).get(norm)
            return granted_turn is not None and granted_turn == turn_id.strip()

    def end_turn(self, session_id: str, turn_id: str) -> int:
        """Revoke every ``control`` grant bound to ``turn_id`` immediately."""
        target = turn_id.strip()
        revoked = 0
        now_utc = datetime.now(timezone.utc)
        with self._lock:
            controls = self._control_grants.get(session_id)
            if controls:
                to_remove = [bid for bid, tid in controls.items() if tid == target]
                for bid in to_remove:
                    del controls[bid]
                    revoked += 1
                    if self._grant_store is not None:
                        self._grant_store.record_revoke(session_id, bid, "control", now_utc)
        return revoked

    def revoke(
        self,
        session_id: str,
        *,
        bundle_id: str | None = None,
        scope: str | None = None,
        turn_id: str | None = None,
    ) -> int:
        """Revoke matching grants for ``session_id``."""
        if turn_id is not None and bundle_id is None and scope in {None, "control"}:
            return self.end_turn(session_id, turn_id)

        norm = normalize_bundle_id(bundle_id) if bundle_id is not None else None
        now_utc = datetime.now(timezone.utc)
        revoked = 0
        with self._lock:
            if scope in {None, "read"}:
                reads = self._read_grants.get(session_id)
                if reads is not None:
                    if norm is None:
                        revoked += len(reads)
                        reads.clear()
                    elif norm in reads:
                        reads.remove(norm)
                        revoked += 1
            if scope in {None, "control"}:
                controls = self._control_grants.get(session_id)
                if controls is not None:
                    if norm is None:
                        if turn_id is None:
                            revoked += len(controls)
                            controls.clear()
                        else:
                            target = turn_id.strip()
                            keys = [bid for bid, tid in controls.items() if tid == target]
                            for key in keys:
                                del controls[key]
                                revoked += 1
                    elif norm in controls:
                        if turn_id is None or controls[norm] == turn_id.strip():
                            del controls[norm]
                            revoked += 1
            if self._grant_store is not None:
                self._grant_store.record_revoke(session_id, norm, scope, now_utc)
        return revoked

    def revoke_session(self, session_id: str) -> None:
        """Wipe all grants, observations, and pending confirmations for ``session_id``."""
        now_utc = datetime.now(timezone.utc)
        with self._lock:
            self._read_grants.pop(session_id, None)
            self._control_grants.pop(session_id, None)
            stale_obs = [oid for oid, obs in self._observations.items() if obs.session_id == session_id]
            for oid in stale_obs:
                del self._observations[oid]
            stale_conf = [cid for cid, conf in self._confirmations.items() if conf.session_id == session_id]
            for cid in stale_conf:
                del self._confirmations[cid]
            if self._grant_store is not None:
                self._grant_store.record_revoke(session_id, None, None, now_utc)

    def create_observation(
        self,
        *,
        session_id: str,
        bundle_id: str,
        pid: int,
        window_id: int,
        title: str,
        raw_elements: Iterable[Mapping[str, Any]],
    ) -> ObservationRecord:
        elements: list[ObservedElement] = []
        by_ref: dict[str, ObservedElement] = {}
        secure_rects: list[dict[str, float]] = []
        for idx, raw in enumerate(raw_elements, start=1):
            el = ObservedElement.from_raw(raw)
            if not el.ref:
                el = ObservedElement(
                    ref=f"e{idx}",
                    role=el.role,
                    title=el.title,
                    description=el.description,
                    value=el.value,
                    is_secure=el.is_secure,
                    subrole=el.subrole,
                    bounds=el.bounds,
                    enabled=el.enabled,
                    in_form=el.in_form,
                )
            elements.append(el)
            by_ref[el.ref] = el
            if el.is_secure and el.bounds is not None:
                secure_rects.append(dict(el.bounds))

        snapshot_hash = compute_snapshot_hash(
            bundle_id=bundle_id,
            pid=pid,
            window_id=window_id,
            elements=elements,
        )
        now = float(self._clock())
        obs = ObservationRecord(
            observation_id=f"obs-{secrets.token_hex(12)}",
            session_id=session_id,
            bundle_id=bundle_id,
            pid=pid,
            window_id=window_id,
            title=title,
            elements_by_ref=by_ref,
            snapshot_hash=snapshot_hash,
            secure_rects=tuple(secure_rects),
            created_at=now,
            expires_at=now + self._observation_ttl_s,
        )
        with self._lock:
            self._prune_expired_locked(now)
            self._observations[obs.observation_id] = obs
        return obs

    def get_observation(self, session_id: str, observation_id: str) -> ObservationRecord | None:
        now = float(self._clock())
        with self._lock:
            self._prune_expired_locked(now)
            obs = self._observations.get(observation_id)
            if obs is None or obs.session_id != session_id:
                return None
            return obs

    def latest_secure_rects(
        self,
        session_id: str,
        *,
        bundle_id: str | None = None,
        window_id: int | None = None,
    ) -> list[dict[str, float]]:
        now = float(self._clock())
        norm = normalize_bundle_id(bundle_id) if bundle_id is not None else None
        rects: list[dict[str, float]] = []
        with self._lock:
            self._prune_expired_locked(now)
            for obs in self._observations.values():
                if obs.session_id != session_id:
                    continue
                if norm is not None and normalize_bundle_id(obs.bundle_id) != norm:
                    continue
                if window_id is not None and obs.window_id != window_id:
                    continue
                rects.extend(dict(r) for r in obs.secure_rects)
        return rects

    def create_confirmation(
        self,
        *,
        session_id: str,
        observation_id: str,
        binding_hash: str,
        effect: ActionEffect,
        bundle_id: str,
        window_id: int,
        ref: str | None,
        role: str | None,
        is_secure: bool,
        requires_foreground: bool,
    ) -> PendingConfirmation:
        now = float(self._clock())
        conf = PendingConfirmation(
            confirmation_id=f"conf-{secrets.token_hex(12)}",
            session_id=session_id,
            observation_id=observation_id,
            binding_hash=binding_hash,
            effect=effect,
            bundle_id=bundle_id,
            window_id=window_id,
            ref=ref,
            role=role,
            is_secure=is_secure,
            requires_foreground=requires_foreground,
            created_at=now,
            expires_at=now + self._confirmation_ttl_s,
        )
        with self._lock:
            self._prune_expired_locked(now)
            self._confirmations[conf.confirmation_id] = conf
        return conf

    def approve_confirmation(
        self,
        session_id: str,
        confirmation_id: str,
        binding_hash: str,
    ) -> PendingConfirmation | None:
        """Mark a pending confirmation approved when ``session_id`` and ``binding_hash`` match."""
        now = float(self._clock())
        with self._lock:
            self._prune_expired_locked(now)
            conf = self._confirmations.get(confirmation_id)
            if (
                conf is None
                or conf.session_id != session_id
                or conf.consumed
                or conf.binding_hash != binding_hash
            ):
                return None
            obs = self._observations.get(conf.observation_id)
            if obs is None or obs.session_id != session_id:
                del self._confirmations[confirmation_id]
                return None
            conf.confirmed = True
            return conf

    def consume_confirmation(
        self,
        session_id: str,
        confirmation_id: str,
        binding_hash: str,
    ) -> bool:
        """Verify and consume an approved single-use confirmation matching ``binding_hash``."""
        now = float(self._clock())
        with self._lock:
            self._prune_expired_locked(now)
            conf = self._confirmations.get(confirmation_id)
            if (
                conf is None
                or conf.session_id != session_id
                or not conf.confirmed
                or conf.consumed
                or conf.binding_hash != binding_hash
            ):
                return False
            conf.consumed = True
            del self._confirmations[confirmation_id]
            return True

    def _prune_expired_locked(self, now: float) -> None:
        expired_obs = [oid for oid, obs in self._observations.items() if obs.expires_at <= now]
        for oid in expired_obs:
            del self._observations[oid]
        expired_conf = [cid for cid, conf in self._confirmations.items() if conf.expires_at <= now]
        for cid in expired_conf:
            del self._confirmations[cid]
