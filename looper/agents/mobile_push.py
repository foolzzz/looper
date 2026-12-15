"""Direct Apple APNs HTTP/2 push sender (ES256 JWT via ``.p8`` auth key).

Design invariants (RFC ``mobile-ios-v0`` §9 & §11):
- Configuration is stored in ``system_settings`` (``mobile.push.config``); the
  ``.p8`` private key lives on the host inside the runtime root with strict
  owner-only permissions (``0600`` / ``0400``, non-symlink) and is NEVER
  returned in API responses or logs.
- All filesystem inspection/reads execute off the event loop via ``file_io.run``.
- ES256 provider tokens are cached for 45 minutes to respect Apple's token
  rotation limits (``TooManyProviderTokenUpdates``).
- Payloads are privacy-safe (short title/body + ``looper`` routing metadata
  containing ``device_id``, ``event_kind``, ``entity_id``) — never raw logs,
  code snippets, or secrets.
- APNs ``410 Unregistered`` or ``400 BadDeviceToken`` automatically clears the
  device's stored ``push_token``.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import hashlib
import importlib.util
import json
import logging
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from ..db import mobile_devices as db_mobile_devices
from ..db import system_settings
from . import file_io

logger = logging.getLogger(__name__)

SETTINGS_KEY = "mobile.push.config"
PUBLIC_URL_SETTINGS_KEY = "mobile.pairing.public_url"

APNS_PROD_BASE = "https://api.push.apple.com"
APNS_SANDBOX_BASE = "https://api.sandbox.push.apple.com"
JWT_CACHE_SECONDS = 45 * 60
P8_MAX_BYTES = 16 * 1024
DEFAULT_COOLDOWN_SECONDS = 300
MAX_TITLE_CHARS = 80
MAX_BODY_CHARS = 160

CONFIGURABLE_EVENTS = (
    "gate_opened",
    "client_confirm",
    "cost_hold",
    "desktop_approval",
    "task_completed",
    "oncall_alert",
)
DEFAULT_EVENTS: dict[str, bool] = {
    "gate_opened": True,
    "client_confirm": True,
    "cost_hold": True,
    "desktop_approval": True,
    "task_completed": True,
    "oncall_alert": True,
}

_TEAM_OR_KEY_ID = re.compile(r"^[A-Z0-9]{10}$")
_BUNDLE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{1,127}$")
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK

_runtime_root: Path | None = None
_jwt_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
_background_tasks: set[asyncio.Task[Any]] = set()


class PushConfigError(ValueError):
    """Invalid APNs push configuration or unreadable ``.p8`` key file."""


def set_runtime_root(runtime_root: Path | None) -> None:
    """Register the server's runtime root for background push hooks."""
    global _runtime_root
    _runtime_root = runtime_root


def get_runtime_root() -> Path | None:
    return _runtime_root


def clear_jwt_cache() -> None:
    _jwt_cache.clear()


def h2_available() -> bool:
    """True when the optional ``h2`` package needed by ``httpx(..., http2=True)`` is installed."""
    return importlib.util.find_spec("h2") is not None


def _default_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "team_id": "",
        "key_id": "",
        "bundle_id": "",
        "p8_key_path": "",
        "environment": "production",
        "events": dict(DEFAULT_EVENTS),
        "cooldown_seconds": DEFAULT_COOLDOWN_SECONDS,
    }


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sanitize_text(value: str, *, limit: int) -> str:
    cleaned = " ".join(ch for ch in str(value or "").replace("\r", " ").replace("\n", " ").split() if ch)
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32)
    return cleaned[:limit]


def _resolve_p8_path(raw_path: str, runtime_root: Path) -> tuple[Path, Path]:
    """Return ``(candidate_path_without_following_leaf, resolved_path)`` both checked under ``runtime_root``."""
    path_str = raw_path.strip()
    if not path_str:
        raise PushConfigError("p8_key_path is required")
    root_resolved = runtime_root.resolve()
    candidate = Path(path_str)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    # Reject symlinks anywhere at the leaf before resolving.
    if candidate.is_symlink():
        raise PushConfigError("APNs .p8 key path must not be a symbolic link")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise PushConfigError("p8_key_path must reside inside the Looper runtime root") from None
    return candidate, resolved


def _read_and_validate_p8_sync(raw_path: str, runtime_root: Path) -> tuple[bytes, str]:
    """Synchronously validate and read a ``.p8`` ECDSA P-256 key inside ``runtime_root``.

    Always invoke via ``await file_io.run(...)`` from async code.
    """
    candidate, resolved = _resolve_p8_path(raw_path, runtime_root)
    fd = None
    try:
        try:
            fd = os.open(candidate, _READ_FLAGS)
        except FileNotFoundError:
            raise PushConfigError(f"APNs .p8 key file not found: {resolved.name}") from None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise PushConfigError("APNs .p8 key path must not be a symbolic link") from None
            raise PushConfigError(f"cannot open APNs .p8 key file: {exc}") from None

        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PushConfigError("APNs .p8 key path must be a regular file")
        if info.st_uid != os.getuid():
            raise PushConfigError("APNs .p8 key file must be owned by the current user")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            raise PushConfigError("APNs .p8 key file must not be group/world readable (run chmod 600)")
        if info.st_size == 0 or info.st_size > P8_MAX_BYTES:
            raise PushConfigError("APNs .p8 key file size is invalid")
        data = b""
        while len(data) <= P8_MAX_BYTES:
            chunk = os.read(fd, P8_MAX_BYTES + 1 - len(data))
            if not chunk:
                break
            data += chunk
        if len(data) > P8_MAX_BYTES:
            raise PushConfigError("APNs .p8 key file exceeds maximum size")
    finally:
        if fd is not None:
            os.close(fd)

    try:
        key = serialization.load_pem_private_key(data, password=None)
    except Exception:
        raise PushConfigError("APNs .p8 key file is not a valid PEM private key") from None
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise PushConfigError("APNs .p8 key must be an ECDSA P-256 (SECP256R1) private key")

    rel = str(resolved.relative_to(runtime_root.resolve()))
    return data, rel


async def validate_p8_key(raw_path: str, runtime_root: Path) -> tuple[bytes, str]:
    """Validate and read a ``.p8`` key file off the event loop."""
    return await file_io.run(_read_and_validate_p8_sync, raw_path, runtime_root)


def sign_apns_jwt(
    *,
    team_id: str,
    key_id: str,
    p8_pem: bytes,
    clock: Callable[[], float] = time.time,
    use_cache: bool = True,
) -> str:
    """Mint (or return cached) ES256 provider JWT for Apple APNs."""
    now = clock()
    fingerprint = hashlib.sha256(p8_pem).hexdigest()
    cache_key = (team_id, key_id, fingerprint)
    if use_cache:
        cached = _jwt_cache.get(cache_key)
        if cached is not None and (now - cached[1]) < JWT_CACHE_SECONDS:
            return cached[0]

    private_key = serialization.load_pem_private_key(p8_pem, password=None)
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
        raise PushConfigError("APNs .p8 key must be an ECDSA P-256 private key")

    header = _b64url(json.dumps({"alg": "ES256", "kid": key_id}, separators=(",", ":")).encode("utf-8"))
    claims = _b64url(json.dumps({"iss": team_id, "iat": int(now)}, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{claims}".encode("ascii")

    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    token = f"{header}.{claims}.{_b64url(raw_sig)}"

    if use_cache:
        _jwt_cache[cache_key] = (token, now)
    return token


def collapse_id_for_event(
    event_kind: str,
    entity_id: str,
    *,
    task_id: str | None = None,
    step_key: str | None = None,
) -> str | None:
    """Compute a deterministic APNs ``apns-collapse-id`` (<= 64 bytes) for collapsible notifications."""
    if event_kind == "gate_opened":
        if task_id and step_key:
            raw = f"gate:{task_id}:{step_key}"
        else:
            raw = f"gate:{entity_id}"
        return raw[:64]
    if event_kind == "desktop_approval":
        return f"desktop:{entity_id}"[:64]
    if event_kind == "cost_hold":
        return f"cost_hold:{entity_id}"[:64]
    if event_kind == "client_confirm":
        return f"client_confirm:{entity_id}"[:64]
    return None


def build_apns_payload(
    *,
    device_id: str,
    event_kind: str,
    entity_id: str,
    title: str,
    body: str = "",
    task_id: str | None = None,
    step_key: str | None = None,
    collapse_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a privacy-safe APNs JSON payload with multi-Looper routing metadata."""
    safe_title = _sanitize_text(title, limit=MAX_TITLE_CHARS) or "Looper"
    safe_body = _sanitize_text(body, limit=MAX_BODY_CHARS)
    alert: dict[str, str] = {"title": safe_title}
    if safe_body:
        alert["body"] = safe_body
    looper_meta: dict[str, Any] = {
        "device_id": device_id,
        "event_kind": event_kind,
        "entity_id": str(entity_id or "")[:128],
    }
    if task_id:
        looper_meta["task_id"] = str(task_id)[:128]
    if step_key:
        looper_meta["step_key"] = str(step_key)[:128]
    if collapse_id:
        looper_meta["apns-collapse-id"] = str(collapse_id)[:64]
    if extra:
        for key, value in extra.items():
            if key in looper_meta or value is None:
                continue
            if isinstance(value, bool):
                looper_meta[key] = value
            elif isinstance(value, (int, float)):
                looper_meta[key] = value
            else:
                looper_meta[key] = _sanitize_text(str(value), limit=128)
    return {
        "aps": {
            "alert": alert,
            "sound": "default",
            "category": event_kind,
        },
        "looper": looper_meta,
    }


def build_gate_opened_payload(
    *,
    device_id: str,
    entity_id: str,
    task_id: str,
    step_key: str,
    title: str,
    body: str = "",
    collapse_id: str | None = None,
) -> dict[str, Any]:
    """Construct an APNs payload for a ``gate_opened`` notification with task/step metadata and collapse id."""
    resolved_collapse = collapse_id or collapse_id_for_event(
        "gate_opened", entity_id, task_id=task_id, step_key=step_key
    )
    return build_apns_payload(
        device_id=device_id,
        event_kind="gate_opened",
        entity_id=entity_id,
        title=title,
        body=body,
        task_id=task_id,
        step_key=step_key,
        collapse_id=resolved_collapse,
    )


def build_desktop_approval_payload(
    *,
    device_id: str,
    entity_id: str,
    bundle_id: str,
    action_kind: str = "action",
    title: str | None = None,
    body: str = "",
    requires_foreground: bool = False,
    collapse_id: str | None = None,
) -> dict[str, Any]:
    """Construct a privacy-safe APNs payload for a Mode C desktop control approval request."""
    safe_bundle = _sanitize_text(bundle_id, limit=128) or "desktop"
    safe_kind = _sanitize_text(action_kind, limit=32) or "action"
    resolved_title = title or f"Desktop Approval · {safe_bundle}"
    resolved_body = body or f"Approve {safe_kind} on {safe_bundle}"
    resolved_collapse = collapse_id or collapse_id_for_event("desktop_approval", entity_id)
    return build_apns_payload(
        device_id=device_id,
        event_kind="desktop_approval",
        entity_id=entity_id,
        title=resolved_title,
        body=resolved_body,
        collapse_id=resolved_collapse,
        extra={
            "bundle_id": safe_bundle,
            "action_kind": safe_kind,
            "requires_foreground": bool(requires_foreground),
        },
    )


def build_silent_dismiss_payload(
    *,
    device_id: str,
    dismiss_entity_id: str,
    event_kind: str = "gate_opened",
    collapse_id: str | None = None,
) -> dict[str, Any]:
    """Construct a silent background APNs payload to dismiss a resolved Gate/Approval across paired devices."""
    looper_meta: dict[str, Any] = {
        "device_id": device_id,
        "event_kind": "dismiss",
        "dismiss_entity_id": str(dismiss_entity_id or "")[:128],
        "source_event_kind": _sanitize_text(event_kind, limit=64) or "gate_opened",
    }
    if collapse_id:
        looper_meta["apns-collapse-id"] = str(collapse_id)[:64]
    return {
        "aps": {
            "content-available": 1,
        },
        "looper": looper_meta,
    }


LIVE_ACTIVITY_TOPIC_SUFFIX = ".push-type.liveactivity"


def liveactivity_headers(
    topic: str,
    timestamp: int | float | None = None,
    *,
    priority: int = 10,
) -> dict[str, str]:
    """Build required APNs HTTP/2 headers for an iOS ActivityKit Live Activity push."""
    cleaned_topic = str(topic or "").strip()
    if not cleaned_topic:
        raise ValueError("topic (bundle_id) must be non-empty")
    if not cleaned_topic.endswith(LIVE_ACTIVITY_TOPIC_SUFFIX):
        cleaned_topic = f"{cleaned_topic}{LIVE_ACTIVITY_TOPIC_SUFFIX}"
    ts = int(time.time() if timestamp is None else timestamp)
    resolved_priority = 10 if priority >= 10 else 5
    return {
        "apns-push-type": "liveactivity",
        "apns-topic": cleaned_topic,
        "apns-priority": str(resolved_priority),
        "apns-expiration": str(ts + 3600),
    }


def build_live_activity_payload(
    task_id: str,
    task_name: str,
    step_label: str,
    progress: float,
    needs_you: bool = False,
    event_type: str = "update",
    timestamp: int | float | None = None,
    *,
    status_text: str | None = None,
    dismissal_date: int | float | None = None,
) -> dict[str, Any]:
    """Construct an APNs ``liveactivity`` JSON payload matching ``LooperTaskActivityAttributes.ContentState``."""
    if event_type not in ("update", "end"):
        raise ValueError("event_type must be 'update' or 'end'")
    ts = int(time.time() if timestamp is None else timestamp)
    clamped_progress = round(min(max(float(progress), 0.0), 1.0), 4)
    safe_task_id = _sanitize_text(str(task_id or ""), limit=128)
    safe_task_name = _sanitize_text(task_name, limit=MAX_TITLE_CHARS) or safe_task_id or "Looper Task"
    safe_step_label = _sanitize_text(step_label, limit=MAX_TITLE_CHARS) or (
        "Completed" if event_type == "end" else "Running"
    )
    if status_text is not None:
        safe_status_text = _sanitize_text(status_text, limit=MAX_BODY_CHARS)
    elif needs_you:
        safe_status_text = "Needs You"
    elif event_type == "end":
        safe_status_text = "Completed"
    else:
        safe_status_text = f"{int(round(clamped_progress * 100))}% complete"

    aps: dict[str, Any] = {
        "timestamp": ts,
        "event": event_type,
        "content-state": {
            "stepLabel": safe_step_label,
            "progress": clamped_progress,
            "statusText": safe_status_text,
            "needsYou": bool(needs_you),
            "updatedAt": ts,
        },
    }
    if event_type == "end":
        aps["dismissal-date"] = int(dismissal_date) if dismissal_date is not None else ts + 300
    return {
        "aps": aps,
        "looper": {
            "task_id": safe_task_id,
            "task_name": safe_task_name,
            "event_kind": "live_activity",
        },
    }


async def load_config(*, pool: Any = None) -> dict[str, Any]:
    """Load APNs configuration from ``system_settings``, merged with defaults."""
    cfg = _default_config()
    rows = await system_settings.get_settings([SETTINGS_KEY], pool=pool)
    raw = rows.get(SETTINGS_KEY)
    if not raw:
        return cfg
    try:
        parsed = json.loads(raw)
    except ValueError:
        return cfg
    if not isinstance(parsed, Mapping):
        return cfg
    cfg["enabled"] = bool(parsed.get("enabled", False))
    for key in ("team_id", "key_id", "bundle_id", "p8_key_path"):
        val = parsed.get(key)
        if isinstance(val, str):
            cfg[key] = val.strip()
    env = parsed.get("environment")
    if env in ("production", "sandbox"):
        cfg["environment"] = env
    raw_events = parsed.get("events")
    if isinstance(raw_events, Mapping):
        cfg["events"] = {k: bool(raw_events.get(k, DEFAULT_EVENTS[k])) for k in CONFIGURABLE_EVENTS}
    cooldown = parsed.get("cooldown_seconds")
    if isinstance(cooldown, int) and not isinstance(cooldown, bool) and 0 <= cooldown <= 86400:
        cfg["cooldown_seconds"] = cooldown
    return cfg


async def load_public_url(*, pool: Any = None) -> str:
    rows = await system_settings.get_settings([PUBLIC_URL_SETTINGS_KEY], pool=pool)
    return (rows.get(PUBLIC_URL_SETTINGS_KEY) or "").strip()


async def save_public_url(url: str | None, *, pool: Any = None) -> str:
    cleaned = (url or "").strip().rstrip("/")
    await system_settings.put_settings({PUBLIC_URL_SETTINGS_KEY: cleaned or None}, pool=pool)
    return cleaned


async def configure(
    changes: Mapping[str, Any],
    *,
    runtime_root: Path | None,
    pool: Any = None,
) -> dict[str, Any]:
    """Validate and persist APNs push configuration. Never returns ``.p8`` key contents."""
    cfg = await load_config(pool=pool)

    if "enabled" in changes:
        if not isinstance(changes["enabled"], bool):
            raise PushConfigError("enabled must be a boolean")
        cfg["enabled"] = changes["enabled"]
    if "team_id" in changes:
        val = str(changes["team_id"] or "").strip().upper()
        if val and not _TEAM_OR_KEY_ID.fullmatch(val):
            raise PushConfigError("team_id must be a 10-character Apple Team ID (A-Z, 0-9)")
        cfg["team_id"] = val
    if "key_id" in changes:
        val = str(changes["key_id"] or "").strip().upper()
        if val and not _TEAM_OR_KEY_ID.fullmatch(val):
            raise PushConfigError("key_id must be a 10-character Apple Key ID (A-Z, 0-9)")
        cfg["key_id"] = val
    if "bundle_id" in changes:
        val = str(changes["bundle_id"] or "").strip()
        if val and not _BUNDLE_ID.fullmatch(val):
            raise PushConfigError("bundle_id must be a valid reverse-DNS identifier (e.g. com.example.looper)")
        cfg["bundle_id"] = val
    if "environment" in changes:
        env = changes["environment"]
        if env not in ("production", "sandbox"):
            raise PushConfigError("environment must be 'production' or 'sandbox'")
        cfg["environment"] = env
    if "p8_key_path" in changes:
        raw_p8 = str(changes["p8_key_path"] or "").strip()
        if raw_p8:
            if runtime_root is None:
                raise PushConfigError("server has no runtime_root to validate p8_key_path")
            _, rel_path = await validate_p8_key(raw_p8, runtime_root)
            cfg["p8_key_path"] = rel_path
        else:
            cfg["p8_key_path"] = ""
    if "events" in changes:
        raw_events = changes["events"]
        if not isinstance(raw_events, Mapping):
            raise PushConfigError("events must be an object of booleans")
        unknown = set(raw_events) - set(CONFIGURABLE_EVENTS)
        if unknown:
            raise PushConfigError(f"unknown push event(s): {', '.join(sorted(unknown))}")
        updated_events = dict(cfg["events"])
        for k, v in raw_events.items():
            if not isinstance(v, bool):
                raise PushConfigError(f"events.{k} must be a boolean")
            updated_events[k] = v
        cfg["events"] = updated_events
    if "cooldown_seconds" in changes:
        cd = changes["cooldown_seconds"]
        if type(cd) is not int or not (0 <= cd <= 86400):
            raise PushConfigError("cooldown_seconds must be an integer between 0 and 86400")
        cfg["cooldown_seconds"] = cd

    if cfg["enabled"]:
        missing = [k for k in ("team_id", "key_id", "bundle_id", "p8_key_path") if not cfg[k]]
        if missing:
            raise PushConfigError(f"cannot enable APNs push without: {', '.join(missing)}")
        if runtime_root is None:
            raise PushConfigError("server has no runtime_root to read APNs .p8 key")
        await validate_p8_key(cfg["p8_key_path"], runtime_root)

    await system_settings.put_settings({SETTINGS_KEY: json.dumps(cfg, ensure_ascii=False)}, pool=pool)
    clear_jwt_cache()
    return await status(runtime_root=runtime_root, pool=pool)


async def status(*, runtime_root: Path | None, pool: Any = None) -> dict[str, Any]:
    """Safe status summary of APNs push configuration and 24h delivery stats (never leaks key content)."""
    cfg = await load_config(pool=pool)
    p8_valid = False
    p8_error = ""
    if cfg["p8_key_path"]:
        if runtime_root is None:
            p8_error = "server has no runtime_root"
        else:
            try:
                await validate_p8_key(cfg["p8_key_path"], runtime_root)
                p8_valid = True
            except PushConfigError as exc:
                p8_error = str(exc)

    configured = bool(cfg["team_id"] and cfg["key_id"] and cfg["bundle_id"] and cfg["p8_key_path"] and p8_valid)
    stats = await db_mobile_devices.recent_push_stats(hours=24, pool=pool)
    targets = await db_mobile_devices.list_push_targets(pool=pool)
    return {
        "enabled": cfg["enabled"],
        "configured": configured,
        "team_id": cfg["team_id"],
        "key_id": cfg["key_id"],
        "bundle_id": cfg["bundle_id"],
        "p8_key_path": cfg["p8_key_path"],
        "p8_key_valid": p8_valid,
        "p8_key_error": p8_error,
        "h2_available": h2_available(),
        "environment": cfg["environment"],
        "events": dict(cfg["events"]),
        "cooldown_seconds": cfg["cooldown_seconds"],
        "stats_24h": stats,
        "active_push_devices": len(targets),
    }


def _apns_endpoint(device_provider: str, server_environment: str, push_token: str) -> str:
    if device_provider == "apns_sandbox" or server_environment == "sandbox":
        base = APNS_SANDBOX_BASE
    else:
        base = APNS_PROD_BASE
    return f"{base}/3/device/{push_token}"


@dataclass(frozen=True)
class DeliveryOutcome:
    device_id: str
    status: str  # "sent" | "failed" | "skipped"
    apns_status: int | None = None
    error_code: str = ""
    token_cleared: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "status": self.status,
            "apns_status": self.apns_status,
            "error_code": self.error_code,
            "token_cleared": self.token_cleared,
        }


async def send_event(
    event_kind: str,
    entity_id: str,
    *,
    title: str,
    body: str = "",
    task_id: str | None = None,
    step_key: str | None = None,
    collapse_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
    device_id: str | None = None,
    dry_run: bool = False,
    runtime_root: Path | None = None,
    pool: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Send a push notification to eligible paired devices.

    When ``event_kind != "test"``, respects ``config.enabled``, ``config.events[event_kind]``,
    and per-device deduplication cooldown. When ``transport`` is supplied, uses it directly
    for deterministic testing without requiring network access or ``h2``.
    """
    cfg = await load_config(pool=pool)
    is_test = event_kind == "test"

    if not is_test:
        if not cfg["enabled"] or not cfg["events"].get(event_kind, False):
            return {"dry_run": dry_run, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    targets = await db_mobile_devices.list_push_targets(device_id=device_id, pool=pool)
    if not targets:
        return {"dry_run": dry_run, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    if dry_run:
        results = [DeliveryOutcome(device["device_id"], "skipped", error_code="dry_run").to_dict() for device in targets]
        return {
            "dry_run": True,
            "attempted": len(targets),
            "sent": 0,
            "failed": 0,
            "skipped": len(targets),
            "results": results,
        }

    root = runtime_root or _runtime_root
    if not (cfg["team_id"] and cfg["key_id"] and cfg["bundle_id"] and cfg["p8_key_path"]) or root is None:
        outcomes = []
        for device in targets:
            await db_mobile_devices.record_push_delivery(
                device["device_id"], event_kind, entity_id, "failed", "apns_not_configured", pool=pool
            )
            outcomes.append(DeliveryOutcome(device["device_id"], "failed", error_code="apns_not_configured").to_dict())
        return {
            "dry_run": False,
            "attempted": len(targets),
            "sent": 0,
            "failed": len(targets),
            "skipped": 0,
            "results": outcomes,
        }

    try:
        p8_pem, _ = await validate_p8_key(cfg["p8_key_path"], root)
        jwt_token = sign_apns_jwt(
            team_id=cfg["team_id"],
            key_id=cfg["key_id"],
            p8_pem=p8_pem,
            clock=clock,
        )
    except PushConfigError as exc:
        logger.warning("mobile_push_send event_kind=%s status=failed error=p8_invalid detail=%s", event_kind, exc)
        outcomes = []
        for device in targets:
            await db_mobile_devices.record_push_delivery(
                device["device_id"], event_kind, entity_id, "failed", "p8_invalid", pool=pool
            )
            outcomes.append(DeliveryOutcome(device["device_id"], "failed", error_code="p8_invalid").to_dict())
        return {
            "dry_run": False,
            "attempted": len(targets),
            "sent": 0,
            "failed": len(targets),
            "skipped": 0,
            "results": outcomes,
        }

    if transport is None and not h2_available():
        logger.warning(
            "mobile_push_send event_kind=%s status=failed error=h2_not_installed "
            "(install optional package 'h2' to enable direct APNs HTTP/2 delivery)",
            event_kind,
        )
        outcomes = []
        for device in targets:
            await db_mobile_devices.record_push_delivery(
                device["device_id"], event_kind, entity_id, "failed", "h2_not_installed", pool=pool
            )
            outcomes.append(DeliveryOutcome(device["device_id"], "failed", error_code="h2_not_installed").to_dict())
        return {
            "dry_run": False,
            "attempted": len(targets),
            "sent": 0,
            "failed": len(targets),
            "skipped": 0,
            "results": outcomes,
        }

    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport
    else:
        client_kwargs["http2"] = True

    outcomes_list: list[DeliveryOutcome] = []
    async with httpx.AsyncClient(**client_kwargs) as client:
        for device in targets:
            dev_id = device["device_id"]
            if not is_test and await db_mobile_devices.was_push_sent_recently(
                dev_id, event_kind, entity_id, cooldown_seconds=cfg["cooldown_seconds"], pool=pool
            ):
                await db_mobile_devices.record_push_delivery(
                    dev_id, event_kind, entity_id, "skipped", "cooldown", pool=pool
                )
                outcomes_list.append(DeliveryOutcome(dev_id, "skipped", error_code="cooldown"))
                continue

            push_token = device["push_token"]
            url = _apns_endpoint(device["push_provider"], cfg["environment"], push_token)
            effective_collapse = collapse_id or collapse_id_for_event(
                event_kind, entity_id, task_id=task_id, step_key=step_key
            )
            payload = build_apns_payload(
                device_id=dev_id,
                event_kind=event_kind,
                entity_id=entity_id,
                title=title,
                body=body,
                task_id=task_id,
                step_key=step_key,
                collapse_id=collapse_id,
                extra=extra,
            )
            req_headers = {
                "authorization": f"bearer {jwt_token}",
                "apns-topic": cfg["bundle_id"],
                "apns-push-type": "alert",
                "apns-priority": "10",
            }
            if effective_collapse:
                req_headers["apns-collapse-id"] = effective_collapse
            try:
                resp = await client.post(url, json=payload, headers=req_headers)
                if resp.status_code == 200:
                    await db_mobile_devices.record_push_delivery(dev_id, event_kind, entity_id, "sent", "", pool=pool)
                    logger.info("mobile_push_send event_kind=%s status=sent apns_status=200 device_id=%s", event_kind, dev_id)
                    outcomes_list.append(DeliveryOutcome(dev_id, "sent", apns_status=200))
                else:
                    apns_reason = ""
                    try:
                        body_json = resp.json()
                        if isinstance(body_json, Mapping):
                            apns_reason = str(body_json.get("reason") or "")
                    except ValueError:
                        pass
                    error_code = f"apns_{resp.status_code}" + (f"_{apns_reason}" if apns_reason else "")
                    token_cleared = False
                    if resp.status_code == 410 or (resp.status_code == 400 and apns_reason == "BadDeviceToken"):
                        token_cleared = await db_mobile_devices.clear_push_token(dev_id, pool=pool)
                    await db_mobile_devices.record_push_delivery(
                        dev_id, event_kind, entity_id, "failed", error_code, pool=pool
                    )
                    logger.warning(
                        "mobile_push_send event_kind=%s status=failed apns_status=%d reason=%s token_cleared=%s device_id=%s",
                        event_kind,
                        resp.status_code,
                        apns_reason or "-",
                        token_cleared,
                        dev_id,
                    )
                    outcomes_list.append(
                        DeliveryOutcome(
                            dev_id,
                            "failed",
                            apns_status=resp.status_code,
                            error_code=error_code,
                            token_cleared=token_cleared,
                        )
                    )
            except Exception as exc:
                error_code = type(exc).__name__
                await db_mobile_devices.record_push_delivery(
                    dev_id, event_kind, entity_id, "failed", error_code, pool=pool
                )
                logger.warning("mobile_push_send event_kind=%s status=failed error=%s device_id=%s", event_kind, error_code, dev_id)
                outcomes_list.append(DeliveryOutcome(dev_id, "failed", error_code=error_code))

    return {
        "dry_run": False,
        "attempted": len(outcomes_list),
        "sent": sum(1 for item in outcomes_list if item.status == "sent"),
        "failed": sum(1 for item in outcomes_list if item.status == "failed"),
        "skipped": sum(1 for item in outcomes_list if item.status == "skipped"),
        "results": [item.to_dict() for item in outcomes_list],
    }


async def send_silent_dismiss(
    dismiss_entity_id: str,
    *,
    event_kind: str = "gate_opened",
    collapse_id: str | None = None,
    exclude_device_id: str | None = None,
    runtime_root: Path | None = None,
    pool: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Emit a silent background APNs push (`content-available: 1`) to dismiss a resolved entity across devices."""
    cfg = await load_config(pool=pool)
    if not cfg["enabled"]:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    targets = await db_mobile_devices.list_push_targets(pool=pool)
    if exclude_device_id:
        targets = [d for d in targets if d["device_id"] != exclude_device_id]
    if not targets:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    root = runtime_root or _runtime_root
    if not (cfg["team_id"] and cfg["key_id"] and cfg["bundle_id"] and cfg["p8_key_path"]) or root is None:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": len(targets), "results": []}

    try:
        p8_pem, _ = await validate_p8_key(cfg["p8_key_path"], root)
        jwt_token = sign_apns_jwt(
            team_id=cfg["team_id"],
            key_id=cfg["key_id"],
            p8_pem=p8_pem,
            clock=clock,
        )
    except PushConfigError:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": len(targets), "skipped": 0, "results": []}

    if transport is None and not h2_available():
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": len(targets), "skipped": 0, "results": []}

    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport
    else:
        client_kwargs["http2"] = True

    effective_collapse = collapse_id or collapse_id_for_event(event_kind, dismiss_entity_id)
    outcomes_list: list[DeliveryOutcome] = []
    async with httpx.AsyncClient(**client_kwargs) as client:
        for device in targets:
            dev_id = device["device_id"]
            url = _apns_endpoint(device["push_provider"], cfg["environment"], device["push_token"])
            payload = build_silent_dismiss_payload(
                device_id=dev_id,
                dismiss_entity_id=dismiss_entity_id,
                event_kind=event_kind,
                collapse_id=effective_collapse,
            )
            req_headers = {
                "authorization": f"bearer {jwt_token}",
                "apns-topic": cfg["bundle_id"],
                "apns-push-type": "background",
                "apns-priority": "5",
            }
            if effective_collapse:
                req_headers["apns-collapse-id"] = effective_collapse
            try:
                resp = await client.post(url, json=payload, headers=req_headers)
                if resp.status_code == 200:
                    outcomes_list.append(DeliveryOutcome(dev_id, "sent", apns_status=200))
                else:
                    apns_reason = ""
                    try:
                        body_json = resp.json()
                        if isinstance(body_json, Mapping):
                            apns_reason = str(body_json.get("reason") or "")
                    except ValueError:
                        pass
                    error_code = f"apns_{resp.status_code}" + (f"_{apns_reason}" if apns_reason else "")
                    token_cleared = False
                    if resp.status_code == 410 or (resp.status_code == 400 and apns_reason == "BadDeviceToken"):
                        token_cleared = await db_mobile_devices.clear_push_token(dev_id, pool=pool)
                    outcomes_list.append(
                        DeliveryOutcome(
                            dev_id,
                            "failed",
                            apns_status=resp.status_code,
                            error_code=error_code,
                            token_cleared=token_cleared,
                        )
                    )
            except Exception as exc:
                outcomes_list.append(DeliveryOutcome(dev_id, "failed", error_code=type(exc).__name__))

    return {
        "dry_run": False,
        "attempted": len(outcomes_list),
        "sent": sum(1 for item in outcomes_list if item.status == "sent"),
        "failed": sum(1 for item in outcomes_list if item.status == "failed"),
        "skipped": sum(1 for item in outcomes_list if item.status == "skipped"),
        "results": [item.to_dict() for item in outcomes_list],
    }


async def send_live_activity_update(
    task_id: str,
    task_name: str,
    step_label: str,
    progress: float,
    *,
    needs_you: bool = False,
    event_type: str = "update",
    status_text: str | None = None,
    timestamp: int | float | None = None,
    dismissal_date: int | float | None = None,
    device_id: str | None = None,
    runtime_root: Path | None = None,
    pool: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Push an ActivityKit Live Activity update/end event to devices tracking ``task_id``."""
    cfg = await load_config(pool=pool)
    if not cfg["enabled"]:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    all_targets = await db_mobile_devices.list_push_targets(device_id=device_id, pool=pool)
    live_targets: list[tuple[Mapping[str, Any], str]] = []
    for device in all_targets:
        tokens = device.get("live_activity_tokens")
        if isinstance(tokens, Mapping):
            la_token = str(tokens.get(task_id) or "").strip()
            if la_token:
                live_targets.append((device, la_token))
    if not live_targets:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": 0, "results": []}

    root = runtime_root or _runtime_root
    if not (cfg["team_id"] and cfg["key_id"] and cfg["bundle_id"] and cfg["p8_key_path"]) or root is None:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": 0, "skipped": len(live_targets), "results": []}

    try:
        p8_pem, _ = await validate_p8_key(cfg["p8_key_path"], root)
        jwt_token = sign_apns_jwt(
            team_id=cfg["team_id"],
            key_id=cfg["key_id"],
            p8_pem=p8_pem,
            clock=clock,
        )
    except PushConfigError:
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": len(live_targets), "skipped": 0, "results": []}

    if transport is None and not h2_available():
        return {"dry_run": False, "attempted": 0, "sent": 0, "failed": len(live_targets), "skipped": 0, "results": []}

    ts = int(clock() if timestamp is None else timestamp)
    payload = build_live_activity_payload(
        task_id,
        task_name,
        step_label,
        progress,
        needs_you=needs_you,
        event_type=event_type,
        timestamp=ts,
        status_text=status_text,
        dismissal_date=dismissal_date,
    )
    req_headers = {
        "authorization": f"bearer {jwt_token}",
        **liveactivity_headers(cfg["bundle_id"], timestamp=ts),
    }

    client_kwargs: dict[str, Any] = {"timeout": 10.0}
    if transport is not None:
        client_kwargs["transport"] = transport
    else:
        client_kwargs["http2"] = True

    outcomes_list: list[DeliveryOutcome] = []
    async with httpx.AsyncClient(**client_kwargs) as client:
        for device, la_token in live_targets:
            dev_id = device["device_id"]
            url = _apns_endpoint(device["push_provider"], cfg["environment"], la_token)
            try:
                resp = await client.post(url, json=payload, headers=req_headers)
                if resp.status_code == 200:
                    outcomes_list.append(DeliveryOutcome(dev_id, "sent", apns_status=200))
                else:
                    apns_reason = ""
                    try:
                        body_json = resp.json()
                        if isinstance(body_json, Mapping):
                            apns_reason = str(body_json.get("reason") or "")
                    except ValueError:
                        pass
                    error_code = f"apns_{resp.status_code}" + (f"_{apns_reason}" if apns_reason else "")
                    outcomes_list.append(
                        DeliveryOutcome(dev_id, "failed", apns_status=resp.status_code, error_code=error_code)
                    )
            except Exception as exc:
                outcomes_list.append(DeliveryOutcome(dev_id, "failed", error_code=type(exc).__name__))

    return {
        "dry_run": False,
        "attempted": len(outcomes_list),
        "sent": sum(1 for item in outcomes_list if item.status == "sent"),
        "failed": sum(1 for item in outcomes_list if item.status == "failed"),
        "skipped": sum(1 for item in outcomes_list if item.status == "skipped"),
        "results": [item.to_dict() for item in outcomes_list],
    }


def schedule_notify(
    event_kind: str,
    entity_id: str,
    *,
    title: str,
    body: str = "",
    task_id: str | None = None,
    step_key: str | None = None,
    collapse_id: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Best-effort, non-blocking background hook for runtime events. Never raises."""
    if _runtime_root is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await send_event(
                event_kind,
                entity_id,
                title=title,
                body=body,
                task_id=task_id,
                step_key=step_key,
                collapse_id=collapse_id,
                extra=extra,
                runtime_root=_runtime_root,
            )
        except Exception:
            logger.debug("mobile push hook ignored error for %s/%s", event_kind, entity_id, exc_info=True)

    task = loop.create_task(_run(), name=f"mobile-push-{event_kind}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def schedule_dismiss(
    dismiss_entity_id: str,
    *,
    event_kind: str = "gate_opened",
    collapse_id: str | None = None,
    exclude_device_id: str | None = None,
) -> None:
    """Best-effort, non-blocking silent dismissal broadcast when a Gate/Approval resolves."""
    if _runtime_root is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _run() -> None:
        try:
            await send_silent_dismiss(
                dismiss_entity_id,
                event_kind=event_kind,
                collapse_id=collapse_id,
                exclude_device_id=exclude_device_id,
                runtime_root=_runtime_root,
            )
        except Exception:
            logger.debug("mobile silent dismiss ignored error for %s/%s", event_kind, dismiss_entity_id, exc_info=True)

    task = loop.create_task(_run(), name=f"mobile-push-dismiss-{event_kind}")
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
