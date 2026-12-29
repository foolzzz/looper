"""In-memory desktop drivers for tests.

``FakeDriver`` scripts the next result of a message kind for transport tests.
``SimulatedDesktopDriver`` provides a rich in-memory desktop environment
(windows, AX element trees, z-order hit testing, synthetic PNG captures,
post-action state transitions, operator takeover, and input release) for
``DesktopService`` and Mode C tool tests without touching any host GUI or TCC.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import struct
import threading
import zlib
from collections.abc import Iterable, Mapping
from typing import Any

from .contract import ContractError, in_use_code, is_in_use
from .policy import (
    BUILTIN_BROWSER_BUNDLE_IDS,
    REDACTED_VALUE,
    SAFE_NAVIGATION_KEYS,
    is_secure_element,
    normalize_bundle_id,
)

_BUSINESS = frozenset({"ok", "forbidden", "no_effect", "browser_app", "audit_unavailable", "desktop_unavailable"})


class FakeDriver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.applied: list[dict] = []
        self.grants: list[tuple[str, dict, str]] = []
        self._queue: dict[str, list[tuple[str, dict]]] = {}
        self._lock = threading.Lock()

    def script(self, kind: str, code: str, body: Mapping | None = None) -> None:
        if code not in _BUSINESS and not is_in_use(code):
            raise ContractError("bad_request", "scripted code")
        with self._lock:
            self._queue.setdefault(kind, []).append((code, dict(body or {})))

    def handle(self, kind: str, body: Mapping, session_id: str) -> tuple[str, Mapping]:
        copied = dict(body)
        with self._lock:
            self.calls.append((kind, copied))
            queued = self._queue.get(kind) or []
            if queued:
                code, payload = queued.pop(0)
            else:
                code, payload = _default(kind, copied)
            if kind == "act" and code == "ok":
                self.applied.append(copied)
            if kind in {"grant", "revoke"} and code == "ok":
                self.grants.append((kind, copied, session_id))
        return code, payload


def scripted_in_use(session_id: str) -> str:
    return in_use_code(session_id)


def _default(kind: str, body: Mapping) -> tuple[str, dict]:
    del body
    if kind == "observe":
        return "ok", {"observation_id": "obs-1", "text": "window"}
    if kind == "screenshot":
        return "ok", {"redacted": True, "password_controls": True, "custom_regions": []}
    if kind == "health":
        return "ok", {"status": "ok"}
    if kind == "request_permissions":
        return "ok", {"ok": True, "prompted": True, "status": "ok"}
    if kind == "stop":
        return "ok", {"stopped": True}
    if kind in {"act", "grant", "revoke"}:
        return "ok", {}
    return "bad_request", {}


def make_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (200, 210, 220)) -> bytes:
    """Create a valid 8-bit RGB PNG filled with ``rgb`` using only the stdlib."""
    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw = row * height
    compressed = zlib.compress(raw)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


class SimulatedDesktopDriver:
    """Deterministic in-memory driver implementing the full ``DesktopDriver`` interface."""

    def __init__(
        self,
        *,
        windows: Iterable[Mapping[str, Any]] | None = None,
        elements: Mapping[int, Iterable[Mapping[str, Any]]] | None = None,
        screenshot_size: tuple[int, int] = (100, 100),
        screenshot_rgb: tuple[int, int, int] = (200, 210, 220),
        accessibility_trusted: bool = True,
        screen_recording_trusted: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self._windows: list[dict[str, Any]] = [
            dict(w) for w in (windows if windows is not None else _default_windows())
        ]
        self._elements: dict[int, list[dict[str, Any]]] = {}
        source_elements = elements if elements is not None else _default_elements()
        for wid, items in source_elements.items():
            self._elements[int(wid)] = [copy.deepcopy(dict(item)) for item in items]
        self.screenshot_size = screenshot_size
        self.screenshot_scale: float = 1.0
        self.screenshot_rgb = screenshot_rgb
        self.accessibility_trusted = accessibility_trusted
        self.screen_recording_trusted = screen_recording_trusted
        self.frontmost_bundle_id = "com.example.Notes"
        self.cursor_position = (10.0, 10.0)
        self.takeover_active = False
        self.fail_screenshot = False
        self.foreground_required_refs: set[str] = set()
        self.no_effect_refs: set[str] = set()
        self.disappear_refs: set[str] = set()
        self.act_started: threading.Event | None = None
        self.act_gate: threading.Event | None = None
        self.release_inputs_gate: threading.Event | None = None
        self.force_reset_count: int = 0

        self.observed_bundles: list[str] = []
        self.screenshot_calls: list[dict[str, Any]] = []
        self.act_calls: list[dict[str, Any]] = []
        self.applied_actions: list[dict[str, Any]] = []
        self.post_to_pid_calls: list[dict[str, Any]] = []
        self.ax_type_fail_refs: set[str] = set()
        self.menu_bar_by_bundle: dict[str, list[str]] = {}
        self.released_inputs_count: int = 0
        self._browser_bundles = {normalize_bundle_id(b) for b in BUILTIN_BROWSER_BUNDLE_IDS}

    def set_windows(self, windows: Iterable[Mapping[str, Any]]) -> None:
        with self._lock:
            self._windows = [dict(w) for w in windows]

    def set_elements(self, window_id: int, items: Iterable[Mapping[str, Any]]) -> None:
        with self._lock:
            self._elements[int(window_id)] = [copy.deepcopy(dict(item)) for item in items]

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok" if (self.accessibility_trusted and self.screen_recording_trusted) else "degraded",
            "platform": "darwin",
            "driver": "simulated",
            "accessibility_trusted": self.accessibility_trusted,
            "screen_recording_trusted": self.screen_recording_trusted,
            "pid": 4242,
            "bundle_id": "com.looper.desktop",
            "frontmost_bundle_id": self.frontmost_bundle_id,
        }

    def request_permissions(self) -> dict[str, Any]:
        return {
            **self.health(),
            "ok": True,
            "prompted": True,
        }

    def list_windows(self, *, extra_browser_bundle_ids: Iterable[str] = ()) -> list[dict[str, Any]]:
        browsers = self._browser_bundles | {normalize_bundle_id(b) for b in extra_browser_bundle_ids}
        with self._lock:
            result = []
            for win in self._windows:
                copied = copy.deepcopy(win)
                copied["is_browser"] = normalize_bundle_id(copied.get("bundle_id")) in browsers
                result.append(copied)
            return result

    def hit_test(self, x: float, y: float, *, extra_browser_bundle_ids: Iterable[str] = ()) -> dict[str, Any] | None:
        for win in self.list_windows(extra_browser_bundle_ids=extra_browser_bundle_ids):
            bounds = win.get("bounds") or {}
            wx = float(bounds.get("x", 0.0))
            wy = float(bounds.get("y", 0.0))
            ww = float(bounds.get("width", 0.0))
            wh = float(bounds.get("height", 0.0))
            if wx <= x < wx + ww and wy <= y < wy + wh:
                return win
        return None

    def observe(
        self,
        bundle_id: str,
        window_id: int | None = None,
        *,
        pid: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.observed_bundles.append(bundle_id)
            target = self._find_window_locked(bundle_id=bundle_id, window_id=window_id, pid=pid)
            if target is None:
                raise LookupError(f"window not found for {bundle_id}")
            wid = int(target["window_id"])
            items = copy.deepcopy(self._elements.get(wid, []))
            return {
                "bundle_id": target["bundle_id"],
                "pid": int(target["pid"]),
                "window_id": wid,
                "title": str(target.get("title") or ""),
                "elements": items,
            }

    def get_app_state(
        self,
        bundle_id: str,
        window_id: int | None = None,
        *,
        pid: int | None = None,
        max_depth: int = 6,
        max_nodes: int = 200,
    ) -> dict[str, Any]:
        del max_depth
        obs = self.observe(bundle_id, window_id=window_id, pid=pid)
        norm = normalize_bundle_id(obs["bundle_id"])
        with self._lock:
            app_windows = [
                copy.deepcopy(w)
                for w in self._windows
                if normalize_bundle_id(w.get("bundle_id")) == norm
            ]
            menu_bar = list(self.menu_bar_by_bundle.get(norm, ["File", "Edit", "View"]))
        elements = list(obs.get("elements") or [])[:max_nodes]
        focused = copy.deepcopy(elements[0]) if elements else None
        return {
            **obs,
            "elements": elements,
            "windows": app_windows,
            "focused_element": focused,
            "menu_bar": menu_bar,
            "frontmost_bundle_id": self.frontmost_bundle_id,
        }

    def reread_element(
        self,
        bundle_id: str,
        window_id: int,
        ref: str,
        *,
        pid: int | None = None,
    ) -> dict[str, Any] | None:
        del bundle_id, pid
        with self._lock:
            if ref in self.disappear_refs:
                return None
            for item in self._elements.get(int(window_id), []):
                if item.get("ref") == ref:
                    copied = copy.deepcopy(item)
                    if is_secure_element(copied.get("role"), subrole=copied.get("subrole"), is_secure=bool(copied.get("is_secure", False))):
                        raw_val = str(copied.get("value") or "")
                        copied["is_secure"] = True
                        copied["value"] = REDACTED_VALUE
                        copied["value_hash"] = hashlib.sha256(raw_val.encode("utf-8")).hexdigest()
                        copied["value_length"] = len(raw_val)
                    return copied
            return None

    def screenshot(
        self,
        *,
        bundle_id: str | None = None,
        window_id: int | None = None,
        exclude_window_ids: Iterable[int] = (),
        mask_rects: Iterable[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        if self.fail_screenshot:
            raise OSError("simulated screenshot failure")
        excluded = [int(wid) for wid in exclude_window_ids]
        masks = [dict(r) for r in mask_rects]
        capture_bounds: dict[str, float] | None = None
        with self._lock:
            self.screenshot_calls.append({
                "bundle_id": bundle_id,
                "window_id": window_id,
                "exclude_window_ids": excluded,
                "mask_rects": masks,
            })
            if window_id is not None:
                for win in self._windows:
                    if int(win.get("window_id", -1)) == int(window_id) and isinstance(win.get("bounds"), Mapping):
                        b = win["bounds"]
                        capture_bounds = {
                            "x": float(b.get("x", 0.0)),
                            "y": float(b.get("y", 0.0)),
                            "width": float(b.get("width", self.screenshot_size[0])),
                            "height": float(b.get("height", self.screenshot_size[1])),
                        }
                        break
        if capture_bounds is None:
            capture_bounds = {
                "x": 0.0,
                "y": 0.0,
                "width": float(self.screenshot_size[0]),
                "height": float(self.screenshot_size[1]),
            }
        scale = max(float(self.screenshot_scale), 1.0)
        px_w = max(1, int(round(capture_bounds["width"] * scale)))
        px_h = max(1, int(round(capture_bounds["height"] * scale)))
        png_bytes = make_solid_png(px_w, px_h, rgb=self.screenshot_rgb)
        return {
            "png_bytes": png_bytes,
            "png_base64": base64.b64encode(png_bytes).decode("ascii"),
            "width": px_w,
            "height": px_h,
            "capture_bounds": capture_bounds,
            "excluded_window_ids": excluded,
            "masked_rects": masks,
            "redacted": True,
            "password_controls": True,
        }

    def act(self, action: Mapping[str, Any]) -> dict[str, Any]:
        copied = copy.deepcopy(dict(action))
        with self._lock:
            self.act_calls.append(copied)
        if self.act_started is not None:
            self.act_started.set()
        if self.act_gate is not None:
            self.act_gate.wait(timeout=5.0)
        ref = copied.get("ref")
        allow_foreground = bool(copied.get("allow_foreground", False))
        if isinstance(ref, str) and ref in self.foreground_required_refs and not allow_foreground:
            return {"ok": False, "requires_foreground": True}
        window_id = int(copied["window_id"])
        act_name = str(copied.get("action") or "")
        with self._lock:
            self.applied_actions.append(copied)
            if isinstance(ref, str) and ref in self.no_effect_refs:
                return {"ok": True, "changed": False}
            if act_name == "coordinate_click":
                return {"ok": True, "changed": True, "delivery_path": "foreground_confirmed"}
            for item in self._elements.get(window_id, []):
                if item.get("ref") == ref:
                    if act_name == "type":
                        item["value"] = str(copied.get("text") or "")
                        if isinstance(ref, str) and ref in self.ax_type_fail_refs:
                            self.post_to_pid_calls.append(copy.deepcopy(copied))
                            return {"ok": True, "changed": True, "delivery_path": "post_to_pid"}
                        return {"ok": True, "changed": True, "delivery_path": "ax"}
                    elif act_name == "select":
                        item["value"] = str(copied.get("option") or "")
                        return {"ok": True, "changed": True, "delivery_path": "ax"}
                    elif act_name == "press":
                        key = str(copied.get("key") or "")
                        if key in SAFE_NAVIGATION_KEYS:
                            # Pure key navigation NEVER invokes kAXPressAction / button activation.
                            item["_last_nav_key"] = key
                            if not allow_foreground:
                                self.post_to_pid_calls.append(copy.deepcopy(copied))
                                return {"ok": True, "changed": True, "delivery_path": "post_to_pid"}
                            return {"ok": True, "changed": True, "delivery_path": "foreground_confirmed"}
                        count = int(item.get("_press_count", 0)) + 1
                        item["_press_count"] = count
                        if item.get("role") == "AXCheckBox":
                            item["value"] = "0" if str(item.get("value") or "0") == "1" else "1"
                        else:
                            item["value"] = f"activated:{count}"
                        return {"ok": True, "changed": True, "delivery_path": "ax"}
                    elif act_name == "click":
                        count = int(item.get("_press_count", 0)) + 1
                        item["_press_count"] = count
                        if item.get("role") == "AXCheckBox":
                            item["value"] = "0" if str(item.get("value") or "0") == "1" else "1"
                        else:
                            item["value"] = f"activated:{count}"
                        return {"ok": True, "changed": True, "delivery_path": "ax"}
                    return {"ok": True, "changed": True, "delivery_path": "ax"}
        return {"ok": False, "changed": False}

    def release_inputs(self) -> dict[str, Any]:
        gate = self.release_inputs_gate
        if gate is not None:
            gate.wait(timeout=5.0)
        with self._lock:
            self.released_inputs_count += 1
            if self.act_gate is not None:
                self.act_gate.set()
        return {"released": True}

    def force_reset(self) -> None:
        with self._lock:
            self.force_reset_count += 1
            if self.act_gate is not None:
                self.act_gate.set()
            if self.release_inputs_gate is not None:
                self.release_inputs_gate.set()

    def operator_took_over(
        self,
        target_window: Mapping[str, Any] | None = None,
        *,
        foreground: bool = False,
    ) -> bool:
        del target_window, foreground
        return bool(self.takeover_active)

    def _find_window_locked(
        self,
        *,
        bundle_id: str | None,
        window_id: int | None,
        pid: int | None,
    ) -> dict[str, Any] | None:
        norm = normalize_bundle_id(bundle_id) if bundle_id else None
        for win in self._windows:
            if window_id is not None and int(win["window_id"]) != int(window_id):
                continue
            if norm is not None and normalize_bundle_id(win.get("bundle_id")) != norm:
                continue
            if pid is not None and int(win["pid"]) != int(pid):
                continue
            return win
        return None


def _default_windows() -> list[dict[str, Any]]:
    return [
        {
            "window_id": 101,
            "pid": 5001,
            "bundle_id": "com.example.Notes",
            "owner_name": "NotesDemo",
            "title": "Demo Note",
            "bounds": {"x": 0.0, "y": 0.0, "width": 60.0, "height": 60.0},
            "layer": 0,
        },
        {
            "window_id": 202,
            "pid": 5002,
            "bundle_id": "com.google.Chrome",
            "owner_name": "Google Chrome",
            "title": "Internal Dashboard",
            "bounds": {"x": 60.0, "y": 0.0, "width": 40.0, "height": 100.0},
            "layer": 0,
        },
    ]


def _default_elements() -> dict[int, list[dict[str, Any]]]:
    return {
        101: [
            {
                "ref": "e1",
                "role": "AXTextField",
                "title": "Title",
                "description": "Note title input",
                "value": "Draft",
                "bounds": {"x": 5.0, "y": 5.0, "width": 40.0, "height": 12.0},
                "enabled": True,
            },
            {
                "ref": "e2",
                "role": "AXButton",
                "title": "Save",
                "description": "Save note",
                "value": "",
                "bounds": {"x": 5.0, "y": 22.0, "width": 20.0, "height": 12.0},
                "enabled": True,
            },
            {
                "ref": "e3",
                "role": "AXSecureTextField",
                "title": "Passphrase",
                "description": "Secret vault password",
                "value": "super-secret-value",
                "bounds": {"x": 5.0, "y": 38.0, "width": 30.0, "height": 12.0},
                "enabled": True,
            },
        ],
    }
