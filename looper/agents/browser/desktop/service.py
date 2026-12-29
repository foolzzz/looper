"""Resident Mode C desktop service wrapping the authenticated AF_UNIX RPC endpoint.

Owns all security and operational invariants on the host side:
- Machine-wide exclusive lease (``MachineLease``) across processes and runtime roots;
- Policy enforcement (immutable browser three-way exclusion, sensitive app denylist,
  per-session ``read`` and per-turn ``control`` grants, server-generated ``observation_id``,
  code-computed ``ActionEffect``, bound single-use confirmations);
- Priority out-of-band ``stop`` handler that halts pending/in-flight actions, releases
  held inputs, and revokes lease, grants, capability, and confirmations immediately;
- Disconnect hook that revokes lease, grants, capability, and pending actions on error;
- Operator input takeover pause before foreground actions and screenshots;
- Post-action AX re-read verification returning ``no_effect`` when target state is unchanged;
- Fail-closed audit logging and masked PNG screenshot storage (blacking out browser window
  rects and ``AXSecureTextField`` rects); if audit or mandatory write screenshot fails, the
  action aborts without executing and returns ``audit_unavailable``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import struct
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .contract import in_use_code
from .lease import DEFAULT_LEASE_TTL_S, LeaseHeldError, MachineLease
from .policy import (
    ALLOWED_PRESS_KEYS,
    REDACTED_VALUE,
    ActionEffect,
    DesktopPolicy,
    GrantStore,
    ObservedElement,
    classify_ax_effect,
    compute_action_binding_hash,
    is_blocked_key_combo,
    normalize_bundle_id,
    requires_operator_confirmation,
)
from .transport import Credentials, DisconnectLog, DisconnectRecord, Endpoint, PeerCredentials

ACTIVE_INDICATOR = "正在使用你的桌面"
DEFAULT_IDLE_TIMEOUT_S = 1800.0
DEFAULT_RETENTION_DAYS = 7
DEFAULT_MAX_AUDIT_BYTES = 2 * 1024 * 1024 * 1024
SERVICE_PID_FILENAME = "service.pid"
_STOP_RELEASE_TIMEOUT_S = 0.5


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte in ``data`` to ``fd``, retrying short writes."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write returned 0 bytes")
        written += n


def _png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n") or len(png_bytes) < 24:
        return 0, 0
    if png_bytes[12:16] != b"IHDR":
        return 0, 0
    width, height = struct.unpack(">II", png_bytes[16:24])
    return int(width), int(height)


def transform_rects_to_image_pixels(
    rects: Iterable[Mapping[str, Any]],
    *,
    capture_bounds: Mapping[str, Any] | None,
    image_width: int,
    image_height: int,
) -> list[dict[str, float]]:
    """Transform screen logical-point rects into capture-image backing pixels (handling origin + Retina scale)."""
    if image_width <= 0 or image_height <= 0:
        return []
    origin_x = 0.0
    origin_y = 0.0
    scale_x = 1.0
    scale_y = 1.0
    if isinstance(capture_bounds, Mapping):
        try:
            origin_x = float(capture_bounds.get("x", 0.0))
            origin_y = float(capture_bounds.get("y", 0.0))
            logical_w = float(capture_bounds.get("width", 0.0))
            logical_h = float(capture_bounds.get("height", 0.0))
            if logical_w > 0 and logical_h > 0:
                scale_x = float(image_width) / logical_w
                scale_y = float(image_height) / logical_h
        except (TypeError, ValueError):
            origin_x = origin_y = 0.0
            scale_x = scale_y = 1.0

    transformed: list[dict[str, float]] = []
    for raw in rects:
        if not isinstance(raw, Mapping):
            continue
        try:
            rx = float(raw["x"])
            ry = float(raw["y"])
            rw = float(raw["width"])
            rh = float(raw["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if rw <= 0 or rh <= 0:
            continue
        px = (rx - origin_x) * scale_x
        py = (ry - origin_y) * scale_y
        pw = rw * scale_x
        ph = rh * scale_y
        transformed.append({"x": px, "y": py, "width": pw, "height": ph})
    return transformed


class AuditStore(Protocol):
    """Optional persistence sink for desktop audit records (e.g. ``browser_actions``)."""

    def record_action(self, record: Mapping[str, Any]) -> None: ...


class DesktopDriver(Protocol):
    """Driver contract implemented by ``SimulatedDesktopDriver`` and ``MacOSDesktopDriver``."""

    def health(self) -> dict[str, Any]: ...
    def list_windows(self, *, extra_browser_bundle_ids: Iterable[str] = ()) -> list[dict[str, Any]]: ...
    def hit_test(
        self, x: float, y: float, *, extra_browser_bundle_ids: Iterable[str] = ()
    ) -> dict[str, Any] | None: ...
    def observe(
        self, bundle_id: str, window_id: int | None = None, *, pid: int | None = None
    ) -> dict[str, Any]: ...
    def reread_element(
        self, bundle_id: str, window_id: int, ref: str, *, pid: int | None = None
    ) -> dict[str, Any] | None: ...
    def screenshot(
        self,
        *,
        bundle_id: str | None = None,
        window_id: int | None = None,
        exclude_window_ids: Iterable[int] = (),
        mask_rects: Iterable[Mapping[str, Any]] = (),
    ) -> dict[str, Any]: ...
    def act(self, action: Mapping[str, Any]) -> dict[str, Any]: ...
    def release_inputs(self) -> dict[str, Any]: ...
    def operator_took_over(
        self, target_window: Mapping[str, Any] | None = None, *, foreground: bool = False
    ) -> bool: ...


@dataclass
class _SessionState:
    session_id: str
    peer: PeerCredentials
    lease_token: str
    opened_at: float
    last_activity_at: float
    action_seq: int = 0
    paused_for_takeover: bool = False
    stopped: threading.Event = field(default_factory=threading.Event)
    last_app_state_elements: dict[tuple[str, int], dict[str, dict[str, Any]]] = field(default_factory=dict)


def mask_png_rects(png_bytes: bytes, rects: Iterable[Mapping[str, Any]]) -> bytes:
    """Black out rectangular pixel regions in an 8-bit RGB/RGBA PNG without external deps."""
    rect_list = []
    for raw in rects:
        if not isinstance(raw, Mapping):
            continue
        try:
            x = int(raw["x"])
            y = int(raw["y"])
            w = int(raw["width"])
            h = int(raw["height"])
        except (KeyError, TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            rect_list.append((x, y, x + w, y + h))
    if not rect_list or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return png_bytes

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_parts: list[bytes] = []
    other_chunks: list[tuple[bytes, bytes]] = []
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        tag = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR" and len(data) >= 13:
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", data[:13])
            if bit_depth != 8 or color_type not in (2, 6) or comp != 0 or filt != 0 or interlace != 0:
                return png_bytes
        elif tag == b"IDAT":
            idat_parts.append(data)
        elif tag == b"IEND":
            break
        else:
            other_chunks.append((tag, data))

    if width <= 0 or height <= 0 or not idat_parts:
        return png_bytes

    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return png_bytes
    if len(raw) < height * (stride + 1):
        return png_bytes

    rows: list[bytearray] = []
    prev = bytearray(stride)
    offset = 0
    for _ in range(height):
        ftype = raw[offset]
        offset += 1
        scan = bytearray(raw[offset : offset + stride])
        offset += stride
        if ftype == 1:  # Sub
            for i in range(bpp, stride):
                scan[i] = (scan[i] + scan[i - bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                scan[i] = (scan[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = scan[i - bpp] if i >= bpp else 0
                scan[i] = (scan[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = scan[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                scan[i] = (scan[i] + pr) & 0xFF
        rows.append(scan)
        prev = scan

    for x0, y0, x1, y1 in rect_list:
        cx0 = max(0, min(width, x0))
        cx1 = max(0, min(width, x1))
        cy0 = max(0, min(height, y0))
        cy1 = max(0, min(height, y1))
        if cx0 >= cx1 or cy0 >= cy1:
            continue
        for py in range(cy0, cy1):
            row = rows[py]
            for px in range(cx0, cx1):
                base = px * bpp
                row[base] = 0
                row[base + 1] = 0
                row[base + 2] = 0
                if bpp == 4:
                    row[base + 3] = 255

    encoded_rows = b"".join(b"\x00" + bytes(row) for row in rows)
    compressed = zlib.compress(encoded_rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    out = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    for tag, data in other_chunks:
        out.append(_chunk(tag, data))
    out.append(_chunk(b"IDAT", compressed))
    out.append(_chunk(b"IEND", b""))
    return b"".join(out)


def decode_png_pixel(png_bytes: bytes, x: int, y: int) -> tuple[int, ...]:
    """Read a single pixel from an 8-bit RGB/RGBA PNG (filter 0). Useful for verification."""
    pos = 8
    width = height = color_type = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        tag = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if tag == b"IHDR":
            width, height, _bit, color_type = struct.unpack(">IIBB", data[:10])
        elif tag == b"IDAT":
            idat_parts.append(data)
        elif tag == b"IEND":
            break
    bpp = 3 if color_type == 2 else 4
    raw = zlib.decompress(b"".join(idat_parts))
    row_offset = y * (1 + width * bpp) + 1
    px_offset = row_offset + x * bpp
    return tuple(raw[px_offset : px_offset + bpp])


def prune_audit_dir(
    audit_dir: Path,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_bytes: int = DEFAULT_MAX_AUDIT_BYTES,
    now_epoch: float | None = None,
) -> int:
    """Remove expired or over-quota PNG screenshots under ``audit_dir``."""
    if not audit_dir.exists():
        return 0
    now = time.time() if now_epoch is None else now_epoch
    cutoff = now - retention_days * 86400.0
    files: list[tuple[float, int, Path]] = []
    for path in audit_dir.rglob("*.png"):
        try:
            st = path.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, path))
    removed = 0
    kept: list[tuple[float, int, Path]] = []
    for mtime, size, path in files:
        if mtime < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
        else:
            kept.append((mtime, size, path))
    total_bytes = sum(size for _, size, _ in kept)
    kept.sort(key=lambda item: item[0])
    for _mtime, size, path in kept:
        if total_bytes <= max_bytes:
            break
        try:
            path.unlink()
            total_bytes -= size
            removed += 1
        except OSError:
            pass
    return removed


class DesktopService:
    """Resident machine-wide Mode C desktop service."""

    def __init__(
        self,
        socket_path: str | Path,
        driver: DesktopDriver,
        *,
        lease_dir: str | Path,
        audit_dir: str | Path,
        db_store: Any | None = None,
        idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
        enabled: bool = True,
        capability_ttl_s: float = 60.0,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
        observation_ttl_s: float = 120.0,
        extra_browser_bundle_ids: Iterable[str] = (),
        extra_forbidden_bundle_ids: Iterable[str] = (),
        expected_uid: int | None = None,
        clock: Callable[[], float] | None = None,
        credentials: Credentials | None = None,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        max_audit_bytes: int = DEFAULT_MAX_AUDIT_BYTES,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.driver = driver
        self.lease_dir = Path(lease_dir)
        self.audit_dir = Path(audit_dir)
        self.db_store = db_store
        self.idle_timeout_s = float(idle_timeout_s)
        self.enabled = enabled
        self.lease_ttl_s = float(lease_ttl_s)
        self.retention_days = int(retention_days)
        self.max_audit_bytes = int(max_audit_bytes)
        self._clock = time.time if clock is None else clock
        self._extra_browsers = tuple(extra_browser_bundle_ids)

        grant_store: GrantStore | None = db_store if hasattr(db_store, "record_grant") else None
        self.lease = MachineLease(self.lease_dir, clock=self._clock)
        self.policy = DesktopPolicy(
            extra_browser_bundle_ids=extra_browser_bundle_ids,
            extra_forbidden_bundle_ids=extra_forbidden_bundle_ids,
            grant_store=grant_store,
            clock=self._clock,
            observation_ttl_s=observation_ttl_s,
        )
        self.disconnect_log = DisconnectLog()
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, _SessionState] = {}
        self._op_lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self.endpoint = Endpoint(
            self.socket_path,
            self._handle,
            self.disconnect_log,
            enabled=enabled,
            expected_uid=expected_uid,
            ttl_s=capability_ttl_s,
            clock=self._clock,
            credentials=credentials,
            on_open=self._on_open,
            on_close=self._on_close,
            on_disconnect=self._on_disconnect,
            concurrent=True,
        )

    def start(self) -> None:
        if not self.enabled:
            return
        self.lease_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.lease_dir, 0o700)
        self.audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.audit_dir, 0o700)
        # Reclaim any stale lease left behind by a SIGKILL'd prior daemon PID.
        self.lease.clear_if_dead_pid()
        self._write_pid_file()
        try:
            self.endpoint.start()
        except Exception:
            self._remove_pid_file()
            raise

    def close(self) -> None:
        with self._sessions_lock:
            session_ids = list(self._sessions)
        for sid in session_ids:
            self._revoke_session_state(sid, reason="service_closed", release_inputs=True)
        self.endpoint.close()
        self._remove_pid_file()
        try:
            prune_audit_dir(
                self.audit_dir,
                retention_days=self.retention_days,
                max_bytes=self.max_audit_bytes,
            )
        except Exception:
            pass

    def _write_pid_file(self) -> None:
        pid_path = self.lease_dir / SERVICE_PID_FILENAME
        tmp_path = self.lease_dir / f".{SERVICE_PID_FILENAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(tmp_path, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            _write_all(fd, f"{os.getpid()}\n".encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        if pid_path.is_symlink():
            pid_path.unlink(missing_ok=True)
        os.replace(tmp_path, pid_path)

    def _remove_pid_file(self) -> None:
        pid_path = self.lease_dir / SERVICE_PID_FILENAME
        try:
            if pid_path.is_file() and not pid_path.is_symlink():
                if pid_path.read_text(encoding="ascii").strip() == str(os.getpid()):
                    pid_path.unlink(missing_ok=True)
        except OSError:
            pass

    def __enter__(self) -> DesktopService:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def approve_confirmation(self, session_id: str, confirmation_id: str, binding_hash: str) -> bool:
        """Directly approve a pending confirmation (for operator confirmation flows/tests)."""
        return self.policy.approve_confirmation(session_id, confirmation_id, binding_hash) is not None

    def emergency_stop_all(self) -> dict[str, Any]:
        """Halt every active session immediately, release inputs, and clear machine lease."""
        with self._sessions_lock:
            session_ids = list(self._sessions)
        for sid in session_ids:
            self._revoke_session_state(sid, reason="emergency_stop", release_inputs=True)
            self.endpoint.drop_session(sid, reason="emergency_stop")
        self.lease.force_revoke(None)
        self._safe_release_inputs()
        return {"stopped": True, "sessions_revoked": session_ids}

    def _on_open(self, session_id: str, peer: PeerCredentials) -> tuple[str, Mapping[str, Any]] | None:
        self._evict_idle_sessions()
        owner = f"uid:{peer.uid}:pid:{peer.pid}"
        try:
            lease_token = self.lease.acquire(session_id, owner, self.lease_ttl_s)
        except LeaseHeldError as exc:
            return exc.code, {"holder_session_id": exc.holder_session_id}
        now = float(self._clock())
        with self._sessions_lock:
            self._sessions[session_id] = _SessionState(
                session_id=session_id,
                peer=peer,
                lease_token=lease_token,
                opened_at=now,
                last_activity_at=now,
            )
        return None

    def _on_close(self, session_id: str, reason: str) -> None:
        self._revoke_session_state(session_id, reason=reason, release_inputs=(reason != "stop"))

    def _on_disconnect(self, record: DisconnectRecord, session_id: str | None) -> None:
        # Any protocol/security violation revokes the offending session immediately.
        if session_id is not None:
            self._revoke_session_state(session_id, reason=f"disconnect:{record.reason}", release_inputs=True)
            self.endpoint.drop_session(session_id, reason=f"disconnect:{record.reason}")

    def _revoke_session_state(self, session_id: str, *, reason: str, release_inputs: bool) -> None:
        with self._sessions_lock:
            state = self._sessions.pop(session_id, None)
        if state is not None:
            state.stopped.set()
        self.policy.revoke_session(session_id)
        self.lease.force_revoke(session_id)
        if release_inputs:
            self._safe_release_inputs()
        self._best_effort_audit(
            session_id=session_id,
            seq=0,
            tool="session.revoke",
            arguments={"reason": reason},
            target=None,
            kind="read",
            effect=ActionEffect.READ.value,
            decision="allowed",
            result="ok",
            screenshots=[],
        )
        try:
            prune_audit_dir(
                self.audit_dir,
                retention_days=self.retention_days,
                max_bytes=self.max_audit_bytes,
            )
        except Exception:
            pass

    def _evict_idle_sessions(self) -> None:
        now = float(self._clock())
        expired: list[str] = []
        with self._sessions_lock:
            for sid, state in self._sessions.items():
                if now - state.last_activity_at >= self.idle_timeout_s:
                    expired.append(sid)
        for sid in expired:
            self._revoke_session_state(sid, reason="idle_timeout", release_inputs=True)
            self.endpoint.drop_session(sid, reason="idle_timeout")

    def _safe_release_inputs(self, *, timeout_s: float = _STOP_RELEASE_TIMEOUT_S) -> bool:
        """Release held inputs with a strict bounded deadline; reset wedged drivers if blocked."""
        done = threading.Event()

        def _worker() -> None:
            try:
                self.driver.release_inputs()
            except Exception:
                pass
            finally:
                done.set()

        t = threading.Thread(target=_worker, name="desktop-release-inputs", daemon=True)
        t.start()
        if done.wait(timeout=timeout_s):
            return True
        force_reset = getattr(self.driver, "force_reset", None)
        if callable(force_reset):
            try:
                force_reset()
            except Exception:
                pass
        return False

    def _handle(self, kind: str, body: Mapping[str, Any], session_id: str) -> tuple[str, dict[str, Any]]:
        # Priority out-of-band stop bypasses the normal operation serialization lock!
        if kind == "stop":
            return self._handle_stop(session_id)

        with self._op_lock:
            return self._handle_serialized(kind, body, session_id)

    def _handle_stop(self, session_id: str) -> tuple[str, dict[str, Any]]:
        # Revoke session state, grants, confirmations, and machine lease FIRST without blocking on driver I/O.
        self._revoke_session_state(session_id, reason="stop", release_inputs=False)
        released = self._safe_release_inputs(timeout_s=_STOP_RELEASE_TIMEOUT_S)
        return "ok", {
            "stopped": True,
            "inputs_released": released,
            "lease_revoked": True,
            "grants_revoked": True,
        }

    def _handle_serialized(self, kind: str, body: Mapping[str, Any], session_id: str) -> tuple[str, dict[str, Any]]:
        self._evict_idle_sessions()
        with self._sessions_lock:
            state = self._sessions.get(session_id)
        if state is None or state.stopped.is_set():
            return "forbidden", {"reason": "session_revoked"}

        now = float(self._clock())
        if now - state.last_activity_at >= self.idle_timeout_s:
            self._revoke_session_state(session_id, reason="idle_timeout", release_inputs=True)
            self.endpoint.drop_session(session_id, reason="idle_timeout")
            return "forbidden", {"reason": "idle_timeout"}

        current_lease = self.lease.current()
        if current_lease is None:
            self._revoke_session_state(session_id, reason="lease_expired", release_inputs=True)
            return "forbidden", {"reason": "lease_expired"}
        if current_lease.session_id != session_id:
            return in_use_code(current_lease.session_id), {"holder_session_id": current_lease.session_id}

        if kind == "health":
            return self._handle_health(state)
        if kind == "request_permissions":
            return self._handle_request_permissions(state)
        if kind == "grant":
            return self._handle_grant(state, body)
        if kind == "revoke":
            return self._handle_revoke(state, body)
        if kind == "observe":
            return self._handle_observe(state, body)
        if kind == "screenshot":
            return self._handle_screenshot(state, body)
        if kind == "act":
            return self._handle_act(state, body)
        return "forbidden", {"reason": "unsupported_kind"}

    def _touch(self, state: _SessionState) -> None:
        now = float(self._clock())
        state.last_activity_at = now
        try:
            self.lease.renew(state.session_id, state.lease_token, self.lease_ttl_s)
        except Exception:
            pass

    def _next_seq(self, state: _SessionState) -> int:
        state.action_seq += 1
        return state.action_seq

    def _handle_health(self, state: _SessionState) -> tuple[str, dict[str, Any]]:
        self._touch(state)
        driver_health = dict(self.driver.health())
        lease_rec = self.lease.current()
        payload: dict[str, Any] = {
            **driver_health,
            "session_id": state.session_id,
            "active_indicator": ACTIVE_INDICATOR,
            "paused_for_takeover": state.paused_for_takeover,
            "lease": lease_rec.to_public_dict() if lease_rec is not None else None,
        }
        return "ok", payload

    def _handle_request_permissions(self, state: _SessionState) -> tuple[str, dict[str, Any]]:
        self._touch(state)
        req_fn = getattr(self.driver, "request_permissions", None)
        if callable(req_fn):
            payload = dict(req_fn())
        else:
            payload = {**dict(self.driver.health()), "ok": True, "prompted": False}
        payload.setdefault("ok", True)
        payload["session_id"] = state.session_id
        return "ok", payload

    def _handle_grant(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        scope = str(body.get("scope") or "").strip()
        if scope == "confirm":
            confirmation_id = body.get("confirmation_id")
            binding_hash = body.get("binding_hash")
            if not isinstance(confirmation_id, str) or not isinstance(binding_hash, str):
                return "forbidden", {"reason": "invalid_confirmation"}
            if not self._preflight_audit_writable():
                return "audit_unavailable", {"reason": "audit_unavailable"}
            conf = self.policy.approve_confirmation(state.session_id, confirmation_id, binding_hash)
            if conf is None:
                return "forbidden", {"reason": "confirmation_invalid_or_expired"}
            seq = self._next_seq(state)
            if not self._write_audit_fail_closed(
                session_id=state.session_id,
                seq=seq,
                tool="desktop.confirm",
                arguments={"confirmation_id": confirmation_id, "binding_hash": binding_hash},
                target={"bundle_id": conf.bundle_id, "ref": conf.ref, "role": conf.role},
                kind="write",
                effect=conf.effect.value,
                decision="confirmed",
                result="ok",
                screenshots=[],
            ):
                conf.confirmed = False
                return "audit_unavailable", {"reason": "audit_write_failed"}
            self._touch(state)
            return "ok", {
                "confirmed": True,
                "confirmation_id": confirmation_id,
                "binding_hash": binding_hash,
                "effect": conf.effect.value,
            }

        bundle_id = body.get("bundle_id")
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            return "forbidden", {"reason": "bundle_id_required"}
        turn_id = body.get("turn_id")
        if turn_id is not None and not isinstance(turn_id, str):
            return "forbidden", {"reason": "invalid_turn_id"}

        denied = self.policy.check_bundle_access(bundle_id)
        if denied is not None:
            self._best_effort_audit(
                session_id=state.session_id,
                seq=self._next_seq(state),
                tool="desktop.grant",
                arguments={"bundle_id": bundle_id, "scope": scope},
                target={"bundle_id": bundle_id},
                kind="write",
                effect=ActionEffect.ACTIVATE.value,
                decision="refused",
                result=denied,
                screenshots=[],
            )
            return denied, {"bundle_id": bundle_id, "reason": denied}

        seq = self._next_seq(state)
        if not self._write_audit_fail_closed(
            session_id=state.session_id,
            seq=seq,
            tool="desktop.grant",
            arguments={"bundle_id": bundle_id, "scope": scope, "turn_id": turn_id},
            target={"bundle_id": bundle_id},
            kind="write",
            effect=ActionEffect.READ.value if scope == "read" else ActionEffect.ACTIVATE.value,
            decision="allowed",
            result="ok",
            screenshots=[],
        ):
            return "audit_unavailable", {"reason": "audit_write_failed"}

        code, result = self.policy.grant(state.session_id, bundle_id, scope, turn_id=turn_id)
        if code == "ok":
            self._touch(state)
        return code, result

    def _handle_revoke(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        bundle_id = body.get("bundle_id")
        scope = body.get("scope")
        turn_id = body.get("turn_id")
        if bundle_id is not None and not isinstance(bundle_id, str):
            return "forbidden", {"reason": "invalid_bundle_id"}
        if scope is not None and not isinstance(scope, str):
            return "forbidden", {"reason": "invalid_scope"}
        if turn_id is not None and not isinstance(turn_id, str):
            return "forbidden", {"reason": "invalid_turn_id"}
        revoked = self.policy.revoke(
            state.session_id,
            bundle_id=bundle_id,
            scope=scope,
            turn_id=turn_id,
        )
        self._best_effort_audit(
            session_id=state.session_id,
            seq=self._next_seq(state),
            tool="desktop.revoke",
            arguments={"bundle_id": bundle_id, "scope": scope, "turn_id": turn_id},
            target={"bundle_id": bundle_id} if bundle_id else None,
            kind="write",
            effect=ActionEffect.READ.value,
            decision="allowed",
            result="ok",
            screenshots=[],
        )
        self._touch(state)
        return "ok", {"revoked": revoked}

    def _handle_observe(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        if body.get("resume") is True:
            state.paused_for_takeover = False

        mode = body.get("mode")
        if mode == "app_state":
            return self._handle_get_app_state(state, body)
        if mode == "wait":
            return self._handle_wait(state, body)

        if body.get("list_windows") is True:
            windows = self.driver.list_windows(extra_browser_bundle_ids=self._extra_browsers)
            sanitized = []
            for win in windows:
                bid = str(win.get("bundle_id") or "")
                is_browser = self.policy.is_browser_bundle(bid) or bool(win.get("is_browser"))
                is_forbidden = self.policy.is_forbidden_bundle(bid)
                entry = {
                    "window_id": int(win.get("window_id", 0)),
                    "pid": int(win.get("pid", 0)),
                    "bundle_id": bid,
                    "owner_name": str(win.get("owner_name") or ""),
                    "title": "[excluded browser window]" if is_browser else str(win.get("title") or ""),
                    "bounds": dict(win.get("bounds") or {}),
                    "layer": int(win.get("layer", 0)),
                    "is_browser": is_browser,
                    "is_forbidden": is_forbidden,
                }
                sanitized.append(entry)
            seq = self._next_seq(state)
            if not self._write_audit_fail_closed(
                session_id=state.session_id,
                seq=seq,
                tool="desktop.list_windows",
                arguments={},
                target=None,
                kind="read",
                effect=ActionEffect.READ.value,
                decision="allowed",
                result="ok",
                screenshots=[],
            ):
                return "audit_unavailable", {"reason": "audit_write_failed"}
            self._touch(state)
            return "ok", {"windows": sanitized, "active_indicator": ACTIVE_INDICATOR}

        bundle_id = body.get("bundle_id")
        window_id = body.get("window_id")
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            return "forbidden", {"reason": "bundle_id_required"}

        # Browser-app exclusion: NEVER read AX tree of any browser window!
        if self.policy.is_browser_bundle(bundle_id):
            self._best_effort_audit(
                session_id=state.session_id,
                seq=self._next_seq(state),
                tool="desktop.observe",
                arguments={"bundle_id": bundle_id},
                target={"bundle_id": bundle_id},
                kind="read",
                effect=ActionEffect.READ.value,
                decision="refused",
                result="browser_app",
                screenshots=[],
            )
            return "browser_app", {
                "excluded": True,
                "bundle_id": bundle_id,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            }

        if self.policy.is_forbidden_bundle(bundle_id):
            self._best_effort_audit(
                session_id=state.session_id,
                seq=self._next_seq(state),
                tool="desktop.observe",
                arguments={"bundle_id": bundle_id},
                target={"bundle_id": bundle_id},
                kind="read",
                effect=ActionEffect.READ.value,
                decision="refused",
                result="forbidden",
                screenshots=[],
            )
            return "forbidden", {"reason": "forbidden_app", "bundle_id": bundle_id}

        if not self.policy.has_read_grant(state.session_id, bundle_id):
            return "forbidden", {"reason": "read_grant_required", "bundle_id": bundle_id}

        health = self.driver.health()
        if not health.get("accessibility_trusted", True):
            return "desktop_unavailable", {"reason": "accessibility_not_trusted", "health": health}

        try:
            raw = self.driver.observe(
                bundle_id,
                int(window_id) if isinstance(window_id, int) and not isinstance(window_id, bool) else None,
            )
        except Exception as exc:
            return "no_effect", {"reason": "observe_failed", "detail": exc.__class__.__name__}

        resolved_bundle = str(raw.get("bundle_id") or bundle_id)
        if self.policy.is_browser_bundle(resolved_bundle):
            return "browser_app", {
                "excluded": True,
                "bundle_id": resolved_bundle,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            }

        obs = self.policy.create_observation(
            session_id=state.session_id,
            bundle_id=resolved_bundle,
            pid=int(raw.get("pid", 0)),
            window_id=int(raw.get("window_id", 0)),
            title=str(raw.get("title") or ""),
            raw_elements=raw.get("elements") or (),
        )
        seq = self._next_seq(state)
        if not self._write_audit_fail_closed(
            session_id=state.session_id,
            seq=seq,
            tool="desktop.observe",
            arguments={"bundle_id": resolved_bundle, "window_id": obs.window_id},
            target={"bundle_id": resolved_bundle, "window_id": obs.window_id, "title": obs.title},
            kind="read",
            effect=ActionEffect.READ.value,
            decision="allowed",
            result="ok",
            screenshots=[],
        ):
            return "audit_unavailable", {"reason": "audit_write_failed"}
        self._touch(state)
        return "ok", {
            "observation_id": obs.observation_id,
            "bundle_id": obs.bundle_id,
            "pid": obs.pid,
            "window_id": obs.window_id,
            "title": obs.title,
            "snapshot_hash": obs.snapshot_hash,
            "elements": [el.to_dict() for el in obs.elements_by_ref.values()],
            "secure_field_count": len(obs.secure_rects),
            "active_indicator": ACTIVE_INDICATOR,
        }

    def _validate_read_target(
        self,
        state: _SessionState,
        bundle_id: Any,
        *,
        tool_name: str,
    ) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(bundle_id, str) or not bundle_id.strip():
            return "forbidden", {"reason": "bundle_id_required"}
        if self.policy.is_browser_bundle(bundle_id):
            self._best_effort_audit(
                session_id=state.session_id,
                seq=self._next_seq(state),
                tool=tool_name,
                arguments={"bundle_id": bundle_id},
                target={"bundle_id": bundle_id},
                kind="read",
                effect=ActionEffect.READ.value,
                decision="refused",
                result="browser_app",
                screenshots=[],
            )
            return "browser_app", {
                "excluded": True,
                "bundle_id": bundle_id,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            }
        if self.policy.is_forbidden_bundle(bundle_id):
            self._best_effort_audit(
                session_id=state.session_id,
                seq=self._next_seq(state),
                tool=tool_name,
                arguments={"bundle_id": bundle_id},
                target={"bundle_id": bundle_id},
                kind="read",
                effect=ActionEffect.READ.value,
                decision="refused",
                result="forbidden",
                screenshots=[],
            )
            return "forbidden", {"reason": "forbidden_app", "bundle_id": bundle_id}
        if not self.policy.has_read_grant(state.session_id, bundle_id):
            return "forbidden", {"reason": "read_grant_required", "bundle_id": bundle_id}
        health = self.driver.health()
        if not health.get("accessibility_trusted", True):
            return "desktop_unavailable", {"reason": "accessibility_not_trusted", "health": health}
        return None

    def _handle_get_app_state(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        bundle_id = body.get("bundle_id")
        if denied := self._validate_read_target(state, bundle_id, tool_name="desktop.get_app_state"):
            return denied
        assert isinstance(bundle_id, str)

        window_id = body.get("window_id")
        resolved_wid = int(window_id) if isinstance(window_id, int) and not isinstance(window_id, bool) else None
        raw_depth = body.get("max_depth", 6)
        raw_nodes = body.get("max_nodes", 200)
        max_depth = max(1, min(12, int(raw_depth))) if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) else 6
        max_nodes = max(1, min(500, int(raw_nodes))) if isinstance(raw_nodes, int) and not isinstance(raw_nodes, bool) else 200

        try:
            getter = getattr(self.driver, "get_app_state", None)
            if callable(getter):
                raw = getter(bundle_id, resolved_wid, max_depth=max_depth, max_nodes=max_nodes)
            else:
                raw = self.driver.observe(bundle_id, resolved_wid)
        except Exception as exc:
            return "no_effect", {"reason": "observe_failed", "detail": exc.__class__.__name__}

        resolved_bundle = str(raw.get("bundle_id") or bundle_id)
        if self.policy.is_browser_bundle(resolved_bundle):
            return "browser_app", {
                "excluded": True,
                "bundle_id": resolved_bundle,
                "summary": "A browser window is present; browser contents are excluded from Mode C desktop access.",
            }
        if self.policy.is_forbidden_bundle(resolved_bundle):
            return "forbidden", {"reason": "forbidden_app", "bundle_id": resolved_bundle}

        obs = self.policy.create_observation(
            session_id=state.session_id,
            bundle_id=resolved_bundle,
            pid=int(raw.get("pid", 0)),
            window_id=int(raw.get("window_id", 0)),
            title=str(raw.get("title") or ""),
            raw_elements=raw.get("elements") or (),
        )
        current_elements = {el.ref: el.to_dict() for el in obs.elements_by_ref.values()}
        delta_key = (normalize_bundle_id(obs.bundle_id), obs.window_id)
        prev_elements = state.last_app_state_elements.get(delta_key)
        delta = _compute_element_delta(prev_elements, current_elements)
        state.last_app_state_elements[delta_key] = current_elements

        focused_raw = raw.get("focused_element")
        focused_safe: dict[str, Any] | None = None
        if isinstance(focused_raw, Mapping):
            is_sec = bool(focused_raw.get("is_secure")) or str(focused_raw.get("role") or "") == "AXSecureTextField"
            focused_safe = {
                "ref": str(focused_raw.get("ref") or "focused"),
                "role": str(focused_raw.get("role") or "AXUnknown"),
                "title": str(focused_raw.get("title") or ""),
                "description": str(focused_raw.get("description") or ""),
                "value": REDACTED_VALUE if is_sec else str(focused_raw.get("value") or ""),
                "is_secure": is_sec,
                "enabled": bool(focused_raw.get("enabled", True)),
            }

        raw_windows = raw.get("windows")
        safe_windows: list[dict[str, Any]] = []
        if isinstance(raw_windows, list):
            for win in raw_windows:
                if not isinstance(win, Mapping):
                    continue
                bid = str(win.get("bundle_id") or resolved_bundle)
                if self.policy.is_browser_bundle(bid) or self.policy.is_forbidden_bundle(bid):
                    continue
                safe_windows.append({
                    "window_id": int(win.get("window_id", 0)),
                    "pid": int(win.get("pid", obs.pid)),
                    "bundle_id": bid,
                    "title": str(win.get("title") or ""),
                    "bounds": dict(win.get("bounds") or {}),
                    "layer": int(win.get("layer", 0)),
                })

        menu_bar = [str(item) for item in (raw.get("menu_bar") or []) if isinstance(item, str)][:20]

        seq = self._next_seq(state)
        if not self._write_audit_fail_closed(
            session_id=state.session_id,
            seq=seq,
            tool="desktop.get_app_state",
            arguments={"bundle_id": resolved_bundle, "window_id": obs.window_id},
            target={"bundle_id": resolved_bundle, "window_id": obs.window_id, "title": obs.title},
            kind="read",
            effect=ActionEffect.READ.value,
            decision="allowed",
            result="ok",
            screenshots=[],
        ):
            return "audit_unavailable", {"reason": "audit_write_failed"}
        self._touch(state)
        return "ok", {
            "observation_id": obs.observation_id,
            "bundle_id": obs.bundle_id,
            "pid": obs.pid,
            "window_id": obs.window_id,
            "title": obs.title,
            "snapshot_hash": obs.snapshot_hash,
            "elements": list(current_elements.values()),
            "windows": safe_windows,
            "focused_element": focused_safe,
            "menu_bar": menu_bar,
            "delta": delta,
            "secure_field_count": len(obs.secure_rects),
            "active_indicator": ACTIVE_INDICATOR,
        }

    def _handle_wait(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        bundle_id = body.get("bundle_id")
        if denied := self._validate_read_target(state, bundle_id, tool_name="desktop.wait"):
            return denied
        assert isinstance(bundle_id, str)

        condition = body.get("condition")
        if condition not in {"text_appears", "element_appears", "element_gone", "window_appears"}:
            return "bad_request", {"reason": "invalid_condition"}

        query = body.get("query")
        if not isinstance(query, Mapping):
            return "bad_request", {"reason": "query_required"}
        q_text = query.get("text")
        q_role = query.get("role")
        q_name = query.get("name")
        if q_text is not None and not isinstance(q_text, str):
            return "bad_request", {"reason": "invalid_query_text"}
        if q_role is not None and not isinstance(q_role, str):
            return "bad_request", {"reason": "invalid_query_role"}
        if q_name is not None and not isinstance(q_name, str):
            return "bad_request", {"reason": "invalid_query_name"}
        if condition != "window_appears" and not any(
            isinstance(v, str) and v.strip() for v in (q_text, q_role, q_name)
        ):
            return "bad_request", {"reason": "query_empty"}

        raw_timeout_ms = body.get("timeout_ms", 5000)
        if isinstance(raw_timeout_ms, bool) or not isinstance(raw_timeout_ms, (int, float)):
            return "bad_request", {"reason": "invalid_timeout_ms"}
        timeout_ms = int(raw_timeout_ms)
        if not 50 <= timeout_ms <= 30000:
            return "bad_request", {"reason": "timeout_ms_out_of_range"}

        raw_poll_ms = body.get("poll_interval_ms", 250)
        if isinstance(raw_poll_ms, bool) or not isinstance(raw_poll_ms, (int, float)):
            return "bad_request", {"reason": "invalid_poll_interval_ms"}
        poll_interval_ms = max(20, min(2000, int(raw_poll_ms)))

        window_id = body.get("window_id")
        resolved_wid = int(window_id) if isinstance(window_id, int) and not isinstance(window_id, bool) else None

        started = time.monotonic()
        deadline = started + (timeout_ms / 1000.0)
        polls = 0

        while True:
            if state.stopped.is_set():
                return "forbidden", {"reason": "session_revoked"}
            polls += 1
            if condition == "window_appears":
                windows = self.driver.list_windows(extra_browser_bundle_ids=self._extra_browsers)
                norm = normalize_bundle_id(bundle_id)
                matched_win = None
                for win in windows:
                    if normalize_bundle_id(win.get("bundle_id")) != norm:
                        continue
                    if resolved_wid is not None and int(win.get("window_id", -1)) != resolved_wid:
                        continue
                    win_title = str(win.get("title") or "")
                    if q_text and q_text.lower() not in win_title.lower():
                        continue
                    if q_name and q_name.lower() not in win_title.lower():
                        continue
                    matched_win = win
                    break
                if matched_win is not None:
                    win_id = int(matched_win.get("window_id", 0))
                    try:
                        raw = self.driver.observe(bundle_id, win_id)
                    except Exception:
                        raw = {
                            "bundle_id": str(matched_win.get("bundle_id") or bundle_id),
                            "pid": int(matched_win.get("pid", 0)),
                            "window_id": win_id,
                            "title": str(matched_win.get("title") or ""),
                            "elements": [],
                        }
                    obs = self.policy.create_observation(
                        session_id=state.session_id,
                        bundle_id=str(raw.get("bundle_id") or bundle_id),
                        pid=int(raw.get("pid", 0)),
                        window_id=int(raw.get("window_id", win_id)),
                        title=str(raw.get("title") or ""),
                        raw_elements=raw.get("elements") or (),
                    )
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    seq = self._next_seq(state)
                    if not self._write_audit_fail_closed(
                        session_id=state.session_id,
                        seq=seq,
                        tool="desktop.wait",
                        arguments={"bundle_id": obs.bundle_id, "condition": condition, "timeout_ms": timeout_ms},
                        target={"bundle_id": obs.bundle_id, "window_id": obs.window_id},
                        kind="read",
                        effect=ActionEffect.READ.value,
                        decision="allowed",
                        result="ok",
                        screenshots=[],
                        duration_ms=elapsed_ms,
                    ):
                        return "audit_unavailable", {"reason": "audit_write_failed"}
                    self._touch(state)
                    return "ok", {
                        "matched": True,
                        "condition": condition,
                        "observation_id": obs.observation_id,
                        "bundle_id": obs.bundle_id,
                        "window_id": obs.window_id,
                        "title": obs.title,
                        "matched_ref": None,
                        "elements": [el.to_dict() for el in obs.elements_by_ref.values()],
                        "elapsed_ms": elapsed_ms,
                        "polls": polls,
                        "active_indicator": ACTIVE_INDICATOR,
                    }
            else:
                raw_obs: dict[str, Any] | None = None
                try:
                    raw_obs = self.driver.observe(bundle_id, resolved_wid)
                except Exception:
                    raw_obs = None
                if raw_obs is not None:
                    obs = self.policy.create_observation(
                        session_id=state.session_id,
                        bundle_id=str(raw_obs.get("bundle_id") or bundle_id),
                        pid=int(raw_obs.get("pid", 0)),
                        window_id=int(raw_obs.get("window_id", 0)),
                        title=str(raw_obs.get("title") or ""),
                        raw_elements=raw_obs.get("elements") or (),
                    )
                    elements = [el.to_dict() for el in obs.elements_by_ref.values()]
                    matched_el = _find_matching_element(
                        elements,
                        window_title=obs.title,
                        condition=condition,
                        text=q_text,
                        role=q_role,
                        name=q_name,
                    )
                    satisfied = (matched_el is None) if condition == "element_gone" else (matched_el is not None)
                    if satisfied:
                        elapsed_ms = int((time.monotonic() - started) * 1000)
                        seq = self._next_seq(state)
                        if not self._write_audit_fail_closed(
                            session_id=state.session_id,
                            seq=seq,
                            tool="desktop.wait",
                            arguments={"bundle_id": obs.bundle_id, "condition": condition, "timeout_ms": timeout_ms},
                            target={"bundle_id": obs.bundle_id, "window_id": obs.window_id},
                            kind="read",
                            effect=ActionEffect.READ.value,
                            decision="allowed",
                            result="ok",
                            screenshots=[],
                            duration_ms=elapsed_ms,
                        ):
                            return "audit_unavailable", {"reason": "audit_write_failed"}
                        self._touch(state)
                        return "ok", {
                            "matched": True,
                            "condition": condition,
                            "observation_id": obs.observation_id,
                            "bundle_id": obs.bundle_id,
                            "window_id": obs.window_id,
                            "title": obs.title,
                            "matched_ref": None if matched_el is None else matched_el.get("ref"),
                            "matched_element": matched_el,
                            "elements": elements,
                            "elapsed_ms": elapsed_ms,
                            "polls": polls,
                            "active_indicator": ACTIVE_INDICATOR,
                        }

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                elapsed_ms = int((time.monotonic() - started) * 1000)
                self._best_effort_audit(
                    session_id=state.session_id,
                    seq=self._next_seq(state),
                    tool="desktop.wait",
                    arguments={"bundle_id": bundle_id, "condition": condition, "timeout_ms": timeout_ms},
                    target={"bundle_id": bundle_id, "window_id": resolved_wid},
                    kind="read",
                    effect=ActionEffect.READ.value,
                    decision="allowed",
                    result="wait_timeout",
                    screenshots=[],
                    duration_ms=elapsed_ms,
                )
                self._touch(state)
                return "ok", {
                    "reason": "wait_timeout",
                    "matched": False,
                    "condition": condition,
                    "bundle_id": bundle_id,
                    "elapsed_ms": elapsed_ms,
                    "polls": polls,
                    "active_indicator": ACTIVE_INDICATOR,
                }
            # Interruptible sleep: SIGUSR1 / emergency stop wakes this immediately (< 200ms).
            if state.stopped.wait(timeout=min(poll_interval_ms / 1000.0, remaining)):
                return "forbidden", {"reason": "session_revoked"}

    def _collect_excluded_windows(
        self,
        session_id: str,
        *,
        windows: list[dict[str, Any]] | None = None,
        exclude_ungranted: bool = False,
    ) -> tuple[list[int], list[dict[str, float]]]:
        """Collect window IDs and screen rects for browsers, forbidden apps, and optionally ungranted apps."""
        win_list = (
            windows
            if windows is not None
            else self.driver.list_windows(extra_browser_bundle_ids=self._extra_browsers)
        )
        ids: list[int] = []
        rects: list[dict[str, float]] = []
        for win in win_list:
            bid = str(win.get("bundle_id") or "")
            is_browser = self.policy.is_browser_bundle(bid) or bool(win.get("is_browser"))
            is_forbidden = self.policy.is_forbidden_bundle(bid)
            is_ungranted = exclude_ungranted and not self.policy.has_read_grant(session_id, bid)
            if is_browser or is_forbidden or is_ungranted:
                ids.append(int(win.get("window_id", 0)))
                bounds = win.get("bounds")
                if isinstance(bounds, Mapping):
                    try:
                        rects.append({
                            "x": float(bounds["x"]),
                            "y": float(bounds["y"]),
                            "width": float(bounds["width"]),
                            "height": float(bounds["height"]),
                        })
                    except (KeyError, TypeError, ValueError):
                        pass
        return ids, rects

    def _capture_masked_screenshot(
        self,
        state: _SessionState,
        *,
        bundle_id: str | None,
        window_id: int | None,
        capture_bounds: Mapping[str, Any] | None = None,
        windows: list[dict[str, Any]] | None = None,
        exclude_ungranted: bool = False,
        extra_mask_rects: Iterable[Mapping[str, Any]] = (),
        seq: int,
        suffix: str,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Capture and mask excluded windows + secure rects (accounting for origin and Retina scale)."""
        excluded_ids, excluded_rects = self._collect_excluded_windows(
            state.session_id,
            windows=windows,
            exclude_ungranted=exclude_ungranted,
        )
        secure_rects = self.policy.latest_secure_rects(
            state.session_id,
            bundle_id=bundle_id,
            window_id=window_id,
        )
        all_masks: list[dict[str, float]] = [*excluded_rects, *secure_rects]
        for r in extra_mask_rects:
            try:
                all_masks.append({
                    "x": float(r["x"]),
                    "y": float(r["y"]),
                    "width": float(r["width"]),
                    "height": float(r["height"]),
                })
            except (KeyError, TypeError, ValueError):
                pass

        shot = self.driver.screenshot(
            bundle_id=bundle_id,
            window_id=window_id,
            exclude_window_ids=excluded_ids,
            mask_rects=all_masks,
        )
        png_bytes = shot.get("png_bytes")
        if png_bytes is None and isinstance(shot.get("png_base64"), str):
            png_bytes = base64.b64decode(shot["png_base64"])

        effective_bounds = shot.get("capture_bounds") if isinstance(shot.get("capture_bounds"), Mapping) else capture_bounds
        masked_png: bytes | None = None
        if isinstance(png_bytes, (bytes, bytearray)) and png_bytes:
            raw_png = bytes(png_bytes)
            img_w, img_h = _png_dimensions(raw_png)
            if img_w <= 0 or img_h <= 0:
                img_w = int(shot.get("width", 0))
                img_h = int(shot.get("height", 0))
            pixel_masks = transform_rects_to_image_pixels(
                all_masks,
                capture_bounds=effective_bounds,
                image_width=img_w,
                image_height=img_h,
            )
            masked_png = mask_png_rects(raw_png, pixel_masks)

        rel_path: str | None = None
        if masked_png is not None:
            session_dir = self.audit_dir / state.session_id
            session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(session_dir, 0o700)
            file_path = session_dir / f"{seq:04d}-{suffix}.png"
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(file_path, flags, 0o600)
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, masked_png)
                os.fsync(fd)
            finally:
                os.close(fd)
            rel_path = f"{state.session_id}/{file_path.name}"

        payload: dict[str, Any] = {
            "redacted": True,
            "password_controls": True,
            "browser_windows_excluded": True,
            "excluded_window_ids": excluded_ids,
            "masked_rects": all_masks,
            "width": int(shot.get("width", 0)),
            "height": int(shot.get("height", 0)),
            "screenshot_path": rel_path,
        }
        if masked_png is not None:
            payload["png_base64"] = base64.b64encode(masked_png).decode("ascii")
        return payload, rel_path

    def _handle_screenshot(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        if state.paused_for_takeover or self.driver.operator_took_over(None, foreground=False):
            state.paused_for_takeover = True
            return "forbidden", {"reason": "operator_takeover_paused"}

        raw_bundle = body.get("bundle_id")
        raw_window_id = body.get("window_id")
        if raw_bundle is not None and (not isinstance(raw_bundle, str) or not raw_bundle.strip()):
            return "bad_request", {"reason": "invalid_bundle_id"}
        if raw_window_id is not None and (isinstance(raw_window_id, bool) or not isinstance(raw_window_id, int)):
            return "bad_request", {"reason": "invalid_window_id"}

        windows = self.driver.list_windows(extra_browser_bundle_ids=self._extra_browsers)
        target_bundle: str | None = raw_bundle.strip() if isinstance(raw_bundle, str) else None
        target_window_id: int | None = int(raw_window_id) if raw_window_id is not None else None
        capture_bounds: Mapping[str, Any] | None = None

        # Always resolve window_id against live windows to enforce browser/forbidden/grant policy.
        if target_window_id is not None:
            matched = next((w for w in windows if int(w.get("window_id", -1)) == target_window_id), None)
            if matched is None:
                return "bad_request", {"reason": "window_not_found", "window_id": target_window_id}
            resolved_bundle = str(matched.get("bundle_id") or "")
            if target_bundle is not None and normalize_bundle_id(target_bundle) != normalize_bundle_id(resolved_bundle):
                return "forbidden", {"reason": "window_bundle_mismatch"}
            target_bundle = resolved_bundle
            if isinstance(matched.get("bounds"), Mapping):
                capture_bounds = matched["bounds"]
        elif target_bundle is not None:
            if self.policy.is_browser_bundle(target_bundle):
                return "browser_app", {"excluded": True, "bundle_id": target_bundle}
            if self.policy.is_forbidden_bundle(target_bundle):
                return "forbidden", {"reason": "forbidden_app", "bundle_id": target_bundle}
            if not self.policy.has_read_grant(state.session_id, target_bundle):
                return "forbidden", {"reason": "read_grant_required", "bundle_id": target_bundle}
            matched = next(
                (w for w in windows if normalize_bundle_id(w.get("bundle_id")) == normalize_bundle_id(target_bundle)),
                None,
            )
            if matched is None:
                return "bad_request", {"reason": "window_not_found", "bundle_id": target_bundle}
            target_window_id = int(matched.get("window_id", 0))
            if isinstance(matched.get("bounds"), Mapping):
                capture_bounds = matched["bounds"]

        if target_bundle is not None:
            if self.policy.is_browser_bundle(target_bundle):
                return "browser_app", {"excluded": True, "bundle_id": target_bundle}
            if self.policy.is_forbidden_bundle(target_bundle):
                return "forbidden", {"reason": "forbidden_app", "bundle_id": target_bundle}
            if not self.policy.has_read_grant(state.session_id, target_bundle):
                return "forbidden", {"reason": "read_grant_required", "bundle_id": target_bundle}

        health = self.driver.health()
        if not health.get("screen_recording_trusted", True):
            return "desktop_unavailable", {"reason": "screen_recording_not_trusted", "health": health}

        # Full-desktop screenshot (target_window_id is None): exclude browsers, forbidden apps, AND ungranted apps.
        exclude_ungranted = target_window_id is None

        seq = self._next_seq(state)
        shot_saved = True
        try:
            payload, rel_path = self._capture_masked_screenshot(
                state,
                bundle_id=target_bundle,
                window_id=target_window_id,
                capture_bounds=capture_bounds,
                windows=windows,
                exclude_ungranted=exclude_ungranted,
                seq=seq,
                suffix="read",
            )
        except Exception:
            # Per RFC section 5: for read screenshots, return without image if storage fails,
            # while audit failure still fails closed.
            shot_saved = False
            rel_path = None
            excluded_ids, excluded_rects = self._collect_excluded_windows(
                state.session_id,
                windows=windows,
                exclude_ungranted=exclude_ungranted,
            )
            payload = {
                "redacted": True,
                "password_controls": True,
                "browser_windows_excluded": True,
                "excluded_window_ids": excluded_ids,
                "masked_rects": excluded_rects,
                "screenshot_saved": False,
                "screenshot_path": None,
            }

        assert payload is not None
        payload["screenshot_saved"] = shot_saved
        payload["active_indicator"] = ACTIVE_INDICATOR
        screenshots = [rel_path] if rel_path else []
        if not self._write_audit_fail_closed(
            session_id=state.session_id,
            seq=seq,
            tool="desktop.screenshot",
            arguments={"bundle_id": target_bundle, "window_id": target_window_id},
            target={"bundle_id": target_bundle, "window_id": target_window_id},
            kind="read",
            effect=ActionEffect.READ.value,
            decision="allowed",
            result="ok",
            screenshots=screenshots,
        ):
            return "audit_unavailable", {"reason": "audit_write_failed"}
        self._touch(state)
        return "ok", payload

    def _handle_act(self, state: _SessionState, body: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
        action_name = body.get("action")
        if not isinstance(action_name, str) or action_name not in {
            "click",
            "type",
            "press",
            "hotkey",
            "select",
            "coordinate_click",
        }:
            return "bad_request", {"reason": "invalid_action"}

        key: str | None = None
        if action_name in ("press", "hotkey"):
            raw_key = body.get("key")
            raw_keys = body.get("keys")
            raw_modifiers = body.get("modifiers")
            combo_to_check: Any = None
            if raw_keys is not None:
                combo_to_check = raw_keys
            elif isinstance(raw_key, str) and isinstance(raw_modifiers, (list, tuple)):
                combo_to_check = [*raw_modifiers, raw_key]
            elif isinstance(raw_key, str):
                combo_to_check = raw_key
            if combo_to_check is not None and is_blocked_key_combo(combo_to_check):
                return "dangerous_shortcut", {"reason": "dangerous_shortcut"}
            if action_name == "hotkey":
                return "bad_request", {"reason": "unsupported_action"}
            if not isinstance(raw_key, str) or raw_key not in ALLOWED_PRESS_KEYS:
                return "bad_request", {"reason": "invalid_key"}
            key = raw_key

        turn_id = body.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id.strip():
            return "forbidden", {"reason": "turn_id_required"}

        observation_id = body.get("observation_id")
        if not isinstance(observation_id, str) or not observation_id.strip():
            return "forbidden", {"reason": "observation_id_required"}

        obs = self.policy.get_observation(state.session_id, observation_id)
        if obs is None:
            return "forbidden", {"reason": "observation_invalid_or_expired"}

        req_bundle = body.get("bundle_id")
        if req_bundle is not None and normalize_bundle_id(str(req_bundle)) != normalize_bundle_id(obs.bundle_id):
            return "forbidden", {"reason": "observation_bundle_mismatch"}
        req_window = body.get("window_id")
        if req_window is not None and (isinstance(req_window, bool) or not isinstance(req_window, int) or req_window != obs.window_id):
            return "forbidden", {"reason": "observation_window_mismatch"}

        denied = self.policy.check_bundle_access(obs.bundle_id)
        if denied is not None:
            return denied, {"reason": denied, "bundle_id": obs.bundle_id}

        coordinate_fallback = action_name == "coordinate_click"
        x_val = body.get("x")
        y_val = body.get("y")
        if coordinate_fallback or x_val is not None or y_val is not None:
            if (
                isinstance(x_val, bool)
                or isinstance(y_val, bool)
                or not isinstance(x_val, (int, float))
                or not isinstance(y_val, (int, float))
                or not math.isfinite(float(x_val))
                or not math.isfinite(float(y_val))
            ):
                return "bad_request", {"reason": "invalid_coordinates"}
            hit = self.driver.hit_test(
                float(x_val),
                float(y_val),
                extra_browser_bundle_ids=self._extra_browsers,
            )
            # Fail closed: NEVER click unverified screen coordinates when hit_test returns None or mismatched window.
            if hit is None:
                return "forbidden", {"reason": "coordinate_no_window"}
            hit_bundle = str(hit.get("bundle_id") or "")
            if self.policy.is_browser_bundle(hit_bundle) or bool(hit.get("is_browser")):
                return "browser_app", {"reason": "browser_app", "bundle_id": hit_bundle}
            if self.policy.is_forbidden_bundle(hit_bundle):
                return "forbidden", {"reason": "forbidden_app", "bundle_id": hit_bundle}
            if int(hit.get("window_id", -1)) != obs.window_id or normalize_bundle_id(hit_bundle) != normalize_bundle_id(obs.bundle_id):
                return "forbidden", {"reason": "coordinate_window_mismatch"}

        ref = body.get("ref")
        element: ObservedElement | None = None
        if not coordinate_fallback:
            if not isinstance(ref, str) or not ref.strip():
                return "forbidden", {"reason": "ref_required"}
            element = obs.elements_by_ref.get(ref)
            if element is None:
                return "no_effect", {"reason": "element_not_found", "ref": ref}
            # Re-verify target element still exists in live window before execution.
            live_before = self.driver.reread_element(obs.bundle_id, obs.window_id, ref, pid=obs.pid)
            if live_before is None:
                return "no_effect", {"reason": "observation_stale", "ref": ref}
            if str(live_before.get("role") or "") != element.role:
                return "no_effect", {"reason": "observation_stale", "ref": ref}
        else:
            live_before = None

        allow_foreground = bool(body.get("allow_foreground", False))
        effect = classify_ax_effect(
            None if element is None else element.role,
            action_name,
            subrole=None if element is None else element.subrole,
            is_secure=False if element is None else element.is_secure,
            key=key,
            in_form=False if element is None else element.in_form,
        )
        is_secure = bool(element.is_secure) if element is not None else False
        needs_confirm = requires_operator_confirmation(
            effect,
            is_secure=is_secure,
            allow_foreground=allow_foreground,
            coordinate_fallback=coordinate_fallback,
        )

        # Build redacted params for audit log (never persist raw secret text)
        # AND binding params incorporating SHA-256 of raw secret text so confirmations cannot be replayed with different text.
        redacted_params: dict[str, Any] = {}
        binding_params: dict[str, Any] = {}
        if "text" in body:
            raw_text = str(body["text"]) if isinstance(body["text"], str) else ""
            if is_secure:
                redacted_params["text"] = REDACTED_VALUE
                binding_params["text_sha256"] = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
            else:
                redacted_params["text"] = body["text"]
                binding_params["text"] = body["text"]
        if key is not None:
            redacted_params["key"] = key
            binding_params["key"] = key
        if "option" in body:
            redacted_params["option"] = body["option"]
            binding_params["option"] = body["option"]
        if coordinate_fallback:
            redacted_params["x"] = float(x_val)  # type: ignore[arg-type]
            redacted_params["y"] = float(y_val)  # type: ignore[arg-type]
            binding_params["x"] = float(x_val)  # type: ignore[arg-type]
            binding_params["y"] = float(y_val)  # type: ignore[arg-type]

        binding_hash = compute_action_binding_hash(
            session_id=state.session_id,
            observation_id=obs.observation_id,
            snapshot_hash=obs.snapshot_hash,
            bundle_id=obs.bundle_id,
            window_id=obs.window_id,
            action=action_name,
            ref=ref if isinstance(ref, str) else None,
            params=binding_params,
            allow_foreground=allow_foreground,
        )

        confirmation_id = body.get("confirmation_id")
        has_control = self.policy.has_control_grant(state.session_id, obs.bundle_id, turn_id)
        if needs_confirm:
            if isinstance(confirmation_id, str) and self.policy.consume_confirmation(
                state.session_id, confirmation_id, binding_hash
            ):
                # Operator explicitly confirmed this exact single-use bound action.
                pass
            else:
                if not has_control:
                    return "forbidden", {
                        "reason": "control_grant_required",
                        "bundle_id": obs.bundle_id,
                        "turn_id": turn_id,
                    }
                pending = self.policy.create_confirmation(
                    session_id=state.session_id,
                    observation_id=obs.observation_id,
                    binding_hash=binding_hash,
                    effect=effect,
                    bundle_id=obs.bundle_id,
                    window_id=obs.window_id,
                    ref=ref if isinstance(ref, str) else None,
                    role=None if element is None else element.role,
                    is_secure=is_secure,
                    requires_foreground=allow_foreground,
                )
                return "forbidden", {
                    "reason": "confirmation_required",
                    "confirmation_id": pending.confirmation_id,
                    "binding_hash": binding_hash,
                    "observation_id": obs.observation_id,
                    "effect": effect.value,
                    "bundle_id": obs.bundle_id,
                    "window_id": obs.window_id,
                    "ref": ref if isinstance(ref, str) else None,
                    "role": None if element is None else element.role,
                    "is_secure": is_secure,
                    "requires_foreground": allow_foreground,
                    "active_indicator": ACTIVE_INDICATOR,
                }
        elif not has_control:
            return "forbidden", {"reason": "control_grant_required", "bundle_id": obs.bundle_id, "turn_id": turn_id}

        # Operator takeover check before foreground actions / write execution.
        target_win = {"bundle_id": obs.bundle_id, "window_id": obs.window_id, "pid": obs.pid}
        if state.paused_for_takeover or self.driver.operator_took_over(target_win, foreground=allow_foreground):
            state.paused_for_takeover = True
            return "forbidden", {"reason": "operator_takeover_paused"}

        health = self.driver.health()
        if not health.get("accessibility_trusted", True):
            return "desktop_unavailable", {"reason": "accessibility_not_trusted", "health": health}

        if state.stopped.is_set():
            return "forbidden", {"reason": "session_revoked"}

        # Fail-closed: mandatory BEFORE screenshot & audit writability check BEFORE executing!
        seq = self._next_seq(state)
        try:
            _before_payload, before_rel = self._capture_masked_screenshot(
                state,
                bundle_id=obs.bundle_id,
                window_id=obs.window_id,
                extra_mask_rects=obs.secure_rects,
                seq=seq,
                suffix="before",
            )
            if before_rel is None:
                raise OSError("before screenshot missing")
        except Exception:
            return "audit_unavailable", {"reason": "before_screenshot_failed"}

        if not self._preflight_audit_writable():
            return "audit_unavailable", {"reason": "audit_unavailable"}

        if state.stopped.is_set():
            return "forbidden", {"reason": "session_revoked"}

        driver_action: dict[str, Any] = {
            "action": action_name,
            "bundle_id": obs.bundle_id,
            "pid": obs.pid,
            "window_id": obs.window_id,
            "ref": ref,
            "allow_foreground": allow_foreground,
        }
        if "text" in body:
            driver_action["text"] = body["text"]
        if key is not None:
            driver_action["key"] = key
        if "option" in body:
            driver_action["option"] = body["option"]
        if coordinate_fallback:
            driver_action["x"] = float(x_val)  # type: ignore[arg-type]
            driver_action["y"] = float(y_val)  # type: ignore[arg-type]

        started = float(self._clock())
        driver_result = self.driver.act(driver_action)
        duration_ms = max(0, int((float(self._clock()) - started) * 1000))

        if state.stopped.is_set():
            self._safe_release_inputs()
            return "forbidden", {"reason": "session_revoked"}

        if driver_result.get("requires_foreground") and not allow_foreground:
            return "forbidden", {
                "reason": "foreground_required",
                "effect": effect.value,
                "observation_id": obs.observation_id,
                "bundle_id": obs.bundle_id,
                "ref": ref,
            }

        # Post-action AX re-read verification.
        changed = bool(driver_result.get("changed", True))
        if not coordinate_fallback and isinstance(ref, str):
            live_after = self.driver.reread_element(obs.bundle_id, obs.window_id, ref, pid=obs.pid)
            changed = _element_state_changed(live_before, live_after)

        # Mandatory AFTER screenshot.
        try:
            _after_payload, after_rel = self._capture_masked_screenshot(
                state,
                bundle_id=obs.bundle_id,
                window_id=obs.window_id,
                extra_mask_rects=obs.secure_rects,
                seq=seq,
                suffix="after",
            )
            if after_rel is None:
                raise OSError("after screenshot missing")
        except Exception:
            return "audit_unavailable", {"reason": "after_screenshot_failed"}

        result_code = "ok" if (driver_result.get("ok", True) and changed) else "no_effect"
        delivery_path = str(
            driver_result.get("delivery_path")
            or ("foreground_confirmed" if allow_foreground else "ax")
        )
        audit_ok = self._write_audit_fail_closed(
            session_id=state.session_id,
            seq=seq,
            tool=f"desktop.{action_name}",
            arguments={
                "action": action_name,
                "bundle_id": obs.bundle_id,
                "window_id": obs.window_id,
                "observation_id": obs.observation_id,
                "ref": ref,
                "turn_id": turn_id,
                "allow_foreground": allow_foreground,
                "delivery_path": delivery_path,
                **redacted_params,
            },
            target={
                "bundle_id": obs.bundle_id,
                "window_id": obs.window_id,
                "ref": ref,
                "role": None if element is None else element.role,
                "title": None if element is None else element.title,
            },
            kind="write",
            effect=effect.value,
            decision="confirmed" if needs_confirm else "allowed",
            confirmation_id=confirmation_id if isinstance(confirmation_id, str) else None,
            result=result_code,
            screenshots=[before_rel, after_rel],
            duration_ms=duration_ms,
        )
        if not audit_ok:
            return "audit_unavailable", {"reason": "audit_write_failed"}

        self._touch(state)
        return result_code, {
            "effect": effect.value,
            "changed": changed,
            "delivery_path": delivery_path,
            "redacted": is_secure,
            "bundle_id": obs.bundle_id,
            "window_id": obs.window_id,
            "ref": ref,
            "before_screenshot": before_rel,
            "after_screenshot": after_rel,
            "active_indicator": ACTIVE_INDICATOR,
        }

    def _preflight_audit_writable(self) -> bool:
        try:
            self.audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            audit_file = self.audit_dir / "audit.jsonl"
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(audit_file, flags, 0o600)
            os.close(fd)
            if self.db_store is not None and hasattr(self.db_store, "check_writable"):
                if not self.db_store.check_writable():
                    return False
            return True
        except Exception:
            return False

    def _write_audit_fail_closed(
        self,
        *,
        session_id: str,
        seq: int,
        tool: str,
        arguments: Mapping[str, Any],
        target: Mapping[str, Any] | None,
        kind: str,
        effect: str,
        decision: str,
        result: str,
        screenshots: list[str],
        confirmation_id: str | None = None,
        duration_ms: int | None = None,
    ) -> bool:
        record = {
            "session_id": session_id,
            "seq": seq,
            "tool": tool,
            "arguments": dict(arguments),
            "target": dict(target) if target is not None else None,
            "kind": kind,
            "effect": effect,
            "level": "external" if kind == "write" else "inside",
            "decision": decision,
            "confirmation_id": confirmation_id,
            "result": result,
            "screenshots": list(screenshots),
            "duration_ms": duration_ms,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            with self._audit_lock:
                self.audit_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(self.audit_dir, 0o700)
                audit_file = self.audit_dir / "audit.jsonl"
                line = (
                    json.dumps(record, ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
                ).encode("ascii")
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                fd = os.open(audit_file, flags, 0o600)
                try:
                    os.fchmod(fd, 0o600)
                    _write_all(fd, line)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                if self.db_store is not None and hasattr(self.db_store, "record_action"):
                    self.db_store.record_action(record)
            return True
        except Exception:
            return False

    def _best_effort_audit(self, **kwargs: Any) -> None:
        try:
            self._write_audit_fail_closed(**kwargs)
        except Exception:
            pass


def _element_state_changed(
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
) -> bool:
    if before is None and after is None:
        return False
    if before is None or after is None:
        return True
    keys = (
        "value",
        "value_hash",
        "value_length",
        "title",
        "description",
        "enabled",
        "role",
        "_press_count",
        "_last_nav_key",
        "checked",
        "selected",
    )
    return any(before.get(k) != after.get(k) for k in keys)


def _compute_element_delta(
    previous: Mapping[str, Mapping[str, Any]] | None,
    current: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    if previous is None:
        return {
            "initial": True,
            "has_changes": True,
            "added_refs": sorted(current.keys()),
            "changed_refs": [],
            "removed_refs": [],
        }
    added = sorted(ref for ref in current if ref not in previous)
    removed = sorted(ref for ref in previous if ref not in current)
    changed = sorted(
        ref for ref in current if ref in previous and _element_state_changed(previous[ref], current[ref])
    )
    return {
        "initial": False,
        "has_changes": bool(added or removed or changed),
        "added_refs": added,
        "changed_refs": changed,
        "removed_refs": removed,
    }


def _find_matching_element(
    elements: Iterable[Mapping[str, Any]],
    *,
    window_title: str,
    condition: str,
    text: str | None,
    role: str | None,
    name: str | None,
) -> dict[str, Any] | None:
    text_needle = text.strip().lower() if isinstance(text, str) and text.strip() else None
    role_needle = role.strip().lower() if isinstance(role, str) and role.strip() else None
    name_needle = name.strip().lower() if isinstance(name, str) and name.strip() else None

    if condition == "text_appears" and text_needle and text_needle in window_title.lower() and not role_needle and not name_needle:
        return {"ref": None, "role": "AXWindow", "title": window_title}

    for el in elements:
        el_role = str(el.get("role") or "")
        el_title = str(el.get("title") or "")
        el_desc = str(el.get("description") or "")
        el_val = "" if el.get("is_secure") else str(el.get("value") or "")
        haystack = f"{el_title}\n{el_desc}\n{el_val}".lower()

        if role_needle and el_role.lower() != role_needle:
            continue
        if name_needle and name_needle not in el_title.lower() and name_needle not in el_desc.lower():
            continue
        if text_needle and text_needle not in haystack:
            continue
        return dict(el)
    return None
