#!/usr/bin/env python3
"""Mode M iOS Simulator build, boot, launch, AX-tree, delta, interaction, and walkthrough driver.

Usage:
    python3 mobile/ios/scripts/simulator-driver.py build [--device "iPhone 18 Pro"]
    python3 mobile/ios/scripts/simulator-driver.py boot [--device "iPhone 18 Pro"]
    python3 mobile/ios/scripts/simulator-driver.py launch [--app <path>] [--deeplink looper://...]
    python3 mobile/ios/scripts/simulator-driver.py screenshot <out.png>
    python3 mobile/ios/scripts/simulator-driver.py smoke [--output /tmp/looper_sim_smoke.png]
    python3 mobile/ios/scripts/simulator-driver.py ax-tree [--max-nodes 500] [--delta] [--cache FILE]
    python3 mobile/ios/scripts/simulator-driver.py open-url <url>
    python3 mobile/ios/scripts/simulator-driver.py tap <x> <y>
    python3 mobile/ios/scripts/simulator-driver.py type <text>
    python3 mobile/ios/scripts/simulator-driver.py walkthrough [--output-dir /tmp/looper-ios-walkthrough]
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

IOS_DIR = Path(__file__).resolve().parents[1]
DEFAULT_SCHEME = "Looper"
DEFAULT_DEVICE_NAME = "iPhone 18 Pro"
DEFAULT_BUNDLE_ID = "dev.looper.ios"
DEFAULT_DERIVED_DATA = Path("/tmp/looper-ios-simulator-derived")
DEFAULT_SMOKE_OUTPUT = Path("/tmp/looper_sim_smoke.png")
DEFAULT_WALKTHROUGH_DIR = Path("/tmp/looper-ios-walkthrough")
DEFAULT_AX_MAX_NODES = 500
DEFAULT_WALKTHROUGH_DEEPLINK = "looper://share?text=ModeM+Walkthrough&url=https://example.com/pr/1"

_AX_FRAME_RECT_RE = re.compile(
    r"\{\{\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\}\s*,\s*\{\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\}\}"
)
_DIFF_FIELDS = ("role", "label", "identifier", "enabled", "focused", "frame", "depth")


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    capture: bool = True,
    check: bool = True,
    timeout: float | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        input=input_text,
        capture_output=capture,
        check=False,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}\n{detail}")
    return result


# ---------------------------------------------------------------------------
# Pure, Testable Mode M AX-Tree Normalization & Incremental Delta Differ
# ---------------------------------------------------------------------------


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(round(value))
    if isinstance(value, str):
        try:
            return int(round(float(value.strip())))
        except ValueError:
            return default
    return default


def _clean_text(value: Any, *, limit: int = 240) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return ""
    cleaned = " ".join(str(value).replace("\r", " ").replace("\n", " ").split())
    return cleaned[:limit]


def _normalize_frame(raw_node: Mapping[str, Any]) -> dict[str, int]:
    """Normalize heterogeneous AX frame payloads into integer ``{x, y, w, h}``."""
    raw_frame = raw_node.get("frame")
    if raw_frame is None:
        raw_frame = raw_node.get("AXFrame")

    if isinstance(raw_frame, Mapping):
        origin = raw_frame.get("origin")
        size = raw_frame.get("size")
        if isinstance(origin, Mapping) or isinstance(size, Mapping):
            orig = origin if isinstance(origin, Mapping) else {}
            sz = size if isinstance(size, Mapping) else {}
            return {
                "x": _to_int(orig.get("x")),
                "y": _to_int(orig.get("y")),
                "w": _to_int(sz.get("width", sz.get("w"))),
                "h": _to_int(sz.get("height", sz.get("h"))),
            }
        return {
            "x": _to_int(raw_frame.get("x")),
            "y": _to_int(raw_frame.get("y")),
            "w": _to_int(raw_frame.get("w", raw_frame.get("width"))),
            "h": _to_int(raw_frame.get("h", raw_frame.get("height"))),
        }

    if isinstance(raw_frame, (list, tuple)) and len(raw_frame) >= 4:
        return {
            "x": _to_int(raw_frame[0]),
            "y": _to_int(raw_frame[1]),
            "w": _to_int(raw_frame[2]),
            "h": _to_int(raw_frame[3]),
        }

    if isinstance(raw_frame, str):
        match = _AX_FRAME_RECT_RE.search(raw_frame)
        if match:
            return {
                "x": _to_int(match.group(1)),
                "y": _to_int(match.group(2)),
                "w": _to_int(match.group(3)),
                "h": _to_int(match.group(4)),
            }

    if any(k in raw_node for k in ("x", "y", "w", "h", "width", "height")):
        return {
            "x": _to_int(raw_node.get("x")),
            "y": _to_int(raw_node.get("y")),
            "w": _to_int(raw_node.get("w", raw_node.get("width"))),
            "h": _to_int(raw_node.get("h", raw_node.get("height"))),
        }

    return {"x": 0, "y": 0, "w": 0, "h": 0}


def _extract_role(raw_node: Mapping[str, Any]) -> str:
    for key in ("role", "AXRole", "type", "elementType", "subrole"):
        text = _clean_text(raw_node.get(key), limit=64)
        if text:
            return text
    return "unknown"


def _extract_label(raw_node: Mapping[str, Any]) -> str:
    for key in (
        "label",
        "AXLabel",
        "title",
        "AXTitle",
        "accessibilityLabel",
        "name",
        "AXDescription",
        "description",
        "value",
        "AXValue",
    ):
        text = _clean_text(raw_node.get(key), limit=240)
        if text:
            return text
    return ""


def _extract_identifier(raw_node: Mapping[str, Any]) -> str:
    for key in ("identifier", "AXUniqueId", "accessibilityIdentifier", "id"):
        text = _clean_text(raw_node.get(key), limit=128)
        if text:
            return text
    return ""


def _extract_bool(raw_node: Mapping[str, Any], keys: tuple[str, ...], *, default: bool) -> bool:
    for key in keys:
        if key in raw_node and raw_node[key] is not None:
            val = raw_node[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                lowered = val.strip().lower()
                if lowered in ("true", "1", "yes"):
                    return True
                if lowered in ("false", "0", "no"):
                    return False
    return default


def _extract_children(raw_node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("children", "AXChildren", "elements", "subviews"):
        child_list = raw_node.get(key)
        if isinstance(child_list, list):
            return [c for c in child_list if isinstance(c, Mapping)]
    return []


def normalize_ax_tree(raw_nodes: Any, *, max_nodes: int = DEFAULT_AX_MAX_NODES) -> dict[str, Any]:
    """Normalize a raw iOS Simulator AX hierarchy into deterministic ``@e1..@eN`` nodes.

    Parameters
    ----------
    raw_nodes:
        A single root AX node dict, a wrapper dict containing ``nodes``/``elements``,
        or a sequence of flat/nested AX node dicts.
    max_nodes:
        Maximum number of normalized nodes to include (defaults to 500).
    """
    if type(max_nodes) is not int or max_nodes < 1:
        raise ValueError("max_nodes must be an integer >= 1")

    roots: list[Mapping[str, Any]] = []
    if raw_nodes is None:
        roots = []
    elif isinstance(raw_nodes, Mapping):
        if isinstance(raw_nodes.get("nodes"), list) and not any(
            k in raw_nodes for k in ("role", "AXRole", "type", "label", "AXLabel")
        ):
            roots = [n for n in raw_nodes["nodes"] if isinstance(n, Mapping)]
        elif isinstance(raw_nodes.get("elements"), list) and not any(
            k in raw_nodes for k in ("role", "AXRole", "type", "label", "AXLabel")
        ):
            roots = [n for n in raw_nodes["elements"] if isinstance(n, Mapping)]
        else:
            roots = [raw_nodes]
    elif isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)):
        roots = [n for n in raw_nodes if isinstance(n, Mapping)]
    else:
        raise TypeError("raw_nodes must be a mapping, a sequence of mappings, or None")

    normalized: list[dict[str, Any]] = []
    truncated = False

    def visit(node: Mapping[str, Any], depth: int) -> None:
        nonlocal truncated
        if len(normalized) >= max_nodes:
            truncated = True
            return

        ref = f"@e{len(normalized) + 1}"
        normalized.append({
            "ref": ref,
            "role": _extract_role(node),
            "label": _extract_label(node),
            "identifier": _extract_identifier(node),
            "enabled": _extract_bool(node, ("enabled", "AXEnabled", "isEnabled"), default=True),
            "focused": _extract_bool(node, ("focused", "AXFocused", "hasFocus", "isFocused"), default=False),
            "frame": _normalize_frame(node),
            "depth": _to_int(node.get("depth"), default=depth) if "depth" in node else depth,
        })

        for child in _extract_children(node):
            if len(normalized) >= max_nodes:
                truncated = True
                return
            visit(child, depth + 1)

    for root in roots:
        if len(normalized) >= max_nodes:
            truncated = True
            break
        visit(root, 0)

    return {
        "nodes": normalized,
        "count": len(normalized),
        "truncated": truncated,
        "max_nodes": max_nodes,
    }


def _snapshot_nodes(snapshot: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if snapshot is None:
        return []
    if isinstance(snapshot, Mapping):
        raw = snapshot.get("nodes")
        if isinstance(raw, list):
            return [dict(n) for n in raw if isinstance(n, Mapping)]
        return []
    if isinstance(snapshot, Sequence) and not isinstance(snapshot, (str, bytes)):
        return [dict(n) for n in snapshot if isinstance(n, Mapping)]
    return []


def diff_ax_snapshots(
    prev: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    curr: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Compute an incremental Mode M AX-tree delta between ``prev`` and ``curr``.

    Returns ``{added, removed, changed, unchanged_count}`` where applying the delta
    to ``prev`` reconstructs every ``@eN`` node in ``curr``.
    """
    prev_nodes = _snapshot_nodes(prev)
    curr_nodes = _snapshot_nodes(curr)

    prev_by_ref = {str(node.get("ref") or ""): node for node in prev_nodes if node.get("ref")}
    curr_by_ref = {str(node.get("ref") or ""): node for node in curr_nodes if node.get("ref")}

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    unchanged_count = 0

    for node in prev_nodes:
        ref = str(node.get("ref") or "")
        if ref and ref not in curr_by_ref:
            removed.append(node)

    for node in curr_nodes:
        ref = str(node.get("ref") or "")
        if not ref:
            continue
        before = prev_by_ref.get(ref)
        if before is None:
            added.append(node)
            continue
        field_changes: dict[str, dict[str, Any]] = {}
        for field in _DIFF_FIELDS:
            if before.get(field) != node.get(field):
                field_changes[field] = {"from": before.get(field), "to": node.get(field)}
        if field_changes:
            changed.append({
                "ref": ref,
                "node": node,
                "changes": field_changes,
            })
        else:
            unchanged_count += 1

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged_count": unchanged_count,
    }


# ---------------------------------------------------------------------------
# Simulator Discovery, Build, Boot, Launch & Screenshot
# ---------------------------------------------------------------------------


def list_available_simulators() -> list[dict[str, Any]]:
    """Return available iOS simulator devices from ``xcrun simctl list devices -j``."""
    proc = _run(["xcrun", "simctl", "list", "devices", "-j"])
    payload = json.loads(proc.stdout)
    devices_by_runtime: dict[str, list[dict[str, Any]]] = payload.get("devices", {})
    available: list[dict[str, Any]] = []
    for runtime_id, entries in devices_by_runtime.items():
        if "iOS" not in runtime_id:
            continue
        for entry in entries:
            if not entry.get("isAvailable", False):
                continue
            item = dict(entry)
            item["runtime"] = runtime_id
            available.append(item)
    return available


def select_simulator(preferred_name: str = DEFAULT_DEVICE_NAME) -> dict[str, Any]:
    """Select an available iOS simulator, preferring an already-booted match or ``preferred_name``."""
    devices = list_available_simulators()
    if not devices:
        raise RuntimeError("No available iOS Simulator devices found via xcrun simctl.")

    exact_matches = [d for d in devices if d.get("name") == preferred_name]
    for dev in exact_matches:
        if dev.get("state") == "Booted":
            return dev
    if exact_matches:
        return exact_matches[0]

    booted_iphones = [d for d in devices if d.get("state") == "Booted" and "iPhone" in str(d.get("name", ""))]
    if booted_iphones:
        return booted_iphones[0]

    iphones = [d for d in devices if "iPhone" in str(d.get("name", ""))]
    if iphones:
        return iphones[0]
    return devices[0]


def find_built_app(derived_data: Path = DEFAULT_DERIVED_DATA) -> Path:
    """Locate the built ``Looper.app`` bundle under ``derived_data``."""
    direct = derived_data / "Build" / "Products" / "Debug-iphonesimulator" / "Looper.app"
    if direct.is_dir():
        return direct
    matches = sorted(derived_data.glob("Build/Products/*-iphonesimulator/*.app"))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"No built iOS Simulator .app found under {derived_data}")


def read_bundle_id(app_path: Path, override: str | None = None) -> str:
    if override:
        return override
    info_plist = app_path / "Info.plist"
    if info_plist.is_file():
        with info_plist.open("rb") as fh:
            data = plistlib.load(fh)
        bundle_id = str(data.get("CFBundleIdentifier") or "").strip()
        if bundle_id:
            return bundle_id
    return DEFAULT_BUNDLE_ID


def cmd_boot(device_name: str) -> dict[str, Any]:
    device = select_simulator(device_name)
    udid = str(device["udid"])
    name = str(device["name"])
    if device.get("state") != "Booted":
        print(f"[boot] Booting simulator {name} ({udid})...", file=sys.stderr)
        boot_proc = _run(["xcrun", "simctl", "boot", udid], check=False)
        if boot_proc.returncode != 0 and "Unable to boot device in current state: Booted" not in (
            boot_proc.stderr or ""
        ):
            raise RuntimeError(f"Failed to boot simulator {udid}: {boot_proc.stderr.strip()}")
    _run(["xcrun", "simctl", "bootstatus", udid, "-b"])
    print(f"[boot] Ready: {name} ({udid})", file=sys.stderr)
    return device


def cmd_build(
    *,
    scheme: str = DEFAULT_SCHEME,
    device_name: str = DEFAULT_DEVICE_NAME,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    configuration: str = "Debug",
) -> Path:
    device = select_simulator(device_name)
    resolved_name = str(device["name"])
    print(f"[build] Running xcodegen generate in {IOS_DIR}...", file=sys.stderr)
    _run(["xcodegen", "generate"], cwd=IOS_DIR)

    destination = f"platform=iOS Simulator,name={resolved_name}"
    print(f"[build] Running xcodebuild -scheme {scheme} -destination '{destination}' build...", file=sys.stderr)
    cmd = [
        "xcodebuild",
        "-project",
        str(IOS_DIR / "Looper.xcodeproj"),
        "-scheme",
        scheme,
        "-configuration",
        configuration,
        "-destination",
        destination,
        "-derivedDataPath",
        str(derived_data),
        "build",
        "CODE_SIGNING_ALLOWED=NO",
        "CODE_SIGNING_REQUIRED=NO",
        "CODE_SIGN_IDENTITY=",
    ]
    _run(cmd, cwd=IOS_DIR)
    app_path = find_built_app(derived_data)
    print(f"[build] Built app bundle: {app_path}", file=sys.stderr)
    return app_path


def _parse_launch_pid(output: str) -> int | None:
    match = re.search(r":\s*(\d+)\s*$", output.strip())
    if match:
        return int(match.group(1))
    return None


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def cmd_launch(
    *,
    udid: str | None = None,
    device_name: str = DEFAULT_DEVICE_NAME,
    app_path: Path | None = None,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    bundle_id: str | None = None,
    deeplink: str | None = None,
) -> tuple[str, str, int | None]:
    target_udid = udid or str(cmd_boot(device_name)["udid"])
    resolved_app = app_path or find_built_app(derived_data)
    resolved_bundle_id = read_bundle_id(resolved_app, override=bundle_id)

    print(f"[launch] Installing {resolved_app.name} ({resolved_bundle_id}) on {target_udid}...", file=sys.stderr)
    _run(["xcrun", "simctl", "terminate", target_udid, resolved_bundle_id], check=False)
    _run(["xcrun", "simctl", "install", target_udid, str(resolved_app)])

    launch_proc = _run(["xcrun", "simctl", "launch", target_udid, resolved_bundle_id])
    pid = _parse_launch_pid(launch_proc.stdout)
    print(f"[launch] Launched {resolved_bundle_id} (pid={pid})", file=sys.stderr)

    if deeplink:
        print(f"[launch] Opening deeplink: {deeplink}", file=sys.stderr)
        _run(["xcrun", "simctl", "openurl", target_udid, deeplink])

    return target_udid, resolved_bundle_id, pid


def cmd_screenshot(output_path: Path, *, udid: str | None = None) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    target = udid or "booted"
    _run(["xcrun", "simctl", "io", target, "screenshot", str(output_path)])
    if not output_path.is_file():
        raise RuntimeError(f"Screenshot was not written to {output_path}")
    header = output_path.read_bytes()[:8]
    if header != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError(f"Screenshot at {output_path} is not a valid PNG file")
    size = output_path.stat().st_size
    print(f"[screenshot] Captured {output_path} ({size} bytes)", file=sys.stderr)
    return output_path


def cmd_smoke(
    *,
    scheme: str = DEFAULT_SCHEME,
    device_name: str = DEFAULT_DEVICE_NAME,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    bundle_id: str | None = None,
    deeplink: str | None = None,
    output_path: Path = DEFAULT_SMOKE_OUTPUT,
    stay_alive_seconds: float = 3.5,
) -> dict[str, Any]:
    app_path = cmd_build(scheme=scheme, device_name=device_name, derived_data=derived_data)
    device = cmd_boot(device_name)
    udid = str(device["udid"])
    _, resolved_bundle_id, pid = cmd_launch(
        udid=udid,
        app_path=app_path,
        derived_data=derived_data,
        bundle_id=bundle_id,
        deeplink=deeplink,
    )

    if pid is None:
        raise RuntimeError(f"simctl launch did not report a PID for {resolved_bundle_id}")

    deadline = time.monotonic() + max(3.1, stay_alive_seconds)
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) crashed before {stay_alive_seconds:.1f}s")
        time.sleep(0.25)

    if not _is_pid_alive(pid):
        raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) exited unexpectedly")

    screenshot = cmd_screenshot(output_path, udid=udid)
    summary = {
        "ok": True,
        "scheme": scheme,
        "device": device["name"],
        "udid": udid,
        "bundle_id": resolved_bundle_id,
        "pid": pid,
        "stay_alive_seconds": stay_alive_seconds,
        "screenshot": str(screenshot),
        "screenshot_bytes": screenshot.stat().st_size,
    }
    print(json.dumps(summary, indent=2))
    return summary


# ---------------------------------------------------------------------------
# Mode M AX-Tree Capture, Interaction & Walkthrough Subcommands
# ---------------------------------------------------------------------------

_JXA_SIMULATOR_AX_SCRIPT = r"""
ObjC.import('stdlib');
function safe(fn, fallback) {
  try { var v = fn(); return (v === undefined || v === null) ? fallback : v; } catch (e) { return fallback; }
}
function run(argv) {
  var limit = parseInt(argv[0] || "500", 10) + 1;
  var se = Application("System Events");
  var procs = se.processes.whose({ name: "Simulator" });
  if (procs.length === 0) {
    return JSON.stringify([]);
  }
  var sim = procs[0];
  var wins = safe(function() { return sim.windows(); }, []);
  if (!wins || wins.length === 0) {
    return JSON.stringify([]);
  }
  var out = [];
  function walk(elem, depth) {
    if (out.length >= limit) return;
    var role = safe(function() { return elem.role(); }, "unknown");
    var label = safe(function() { return elem.description(); }, "") ||
                safe(function() { return elem.title(); }, "") ||
                safe(function() { return elem.name(); }, "");
    var pos = safe(function() { return elem.position(); }, [0, 0]);
    var sz = safe(function() { return elem.size(); }, [0, 0]);
    var enabled = safe(function() { return elem.enabled(); }, true);
    var focused = safe(function() { return elem.focused(); }, false);
    out.push({
      role: String(role || "unknown"),
      label: String(label || ""),
      enabled: Boolean(enabled),
      focused: Boolean(focused),
      frame: { x: pos[0] || 0, y: pos[1] || 0, w: sz[0] || 0, h: sz[1] || 0 },
      depth: depth
    });
    var children = safe(function() { return elem.uiElements(); }, []);
    for (var i = 0; i < children.length && out.length < limit; i++) {
      walk(children[i], depth + 1);
    }
  }
  walk(wins[0], 0);
  return JSON.stringify(out);
}
"""


def capture_raw_ax_tree(udid: str, *, max_nodes: int = DEFAULT_AX_MAX_NODES) -> tuple[Any, str]:
    """Capture a raw accessibility tree from the booted Simulator.

    Prefers ``idb ui describe-all`` when installed, falls back to macOS System Events
    inspection of Simulator.app, and finally returns a minimal booted-device root node
    so callers always receive deterministic JSON.
    """
    if shutil.which("idb"):
        try:
            proc = _run(["idb", "ui", "describe-all", "--udid", udid, "--json"], check=False, timeout=10.0)
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout), "idb"
        except Exception:
            pass

    if sys.platform == "darwin" and shutil.which("osascript"):
        try:
            proc = _run(
                ["osascript", "-l", "JavaScript", "-e", _JXA_SIMULATOR_AX_SCRIPT, str(max_nodes)],
                check=False,
                timeout=10.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, list) and parsed:
                    return parsed, "osascript"
        except Exception:
            pass

    return [
        {
            "role": "Application",
            "label": "Simulator",
            "identifier": udid,
            "enabled": True,
            "focused": True,
            "frame": {"x": 0, "y": 0, "w": 0, "h": 0},
        }
    ], "simctl_fallback"


def _resolve_target_udid(udid: str | None, device_name: str) -> str:
    if udid:
        return udid
    return str(select_simulator(device_name)["udid"])


def cmd_ax_tree(
    *,
    udid: str | None = None,
    device_name: str = DEFAULT_DEVICE_NAME,
    max_nodes: int = DEFAULT_AX_MAX_NODES,
    delta: bool = False,
    cache_path: Path | None = None,
    raw_file: Path | None = None,
) -> dict[str, Any]:
    if raw_file is not None:
        raw_nodes = json.loads(raw_file.read_text(encoding="utf-8"))
        source = "raw_file"
        resolved_udid = udid or "offline"
    else:
        resolved_udid = _resolve_target_udid(udid, device_name)
        raw_nodes, source = capture_raw_ax_tree(resolved_udid, max_nodes=max_nodes)

    snapshot = normalize_ax_tree(raw_nodes, max_nodes=max_nodes)
    snapshot["source"] = source
    snapshot["udid"] = resolved_udid

    effective_cache = cache_path or (
        Path(f"/tmp/looper_ax_cache_{resolved_udid}.json") if delta else None
    )

    if delta:
        prev_snapshot: dict[str, Any] | None = None
        if effective_cache is not None and effective_cache.is_file():
            try:
                prev_snapshot = json.loads(effective_cache.read_text(encoding="utf-8"))
            except ValueError:
                prev_snapshot = None
        diff_payload = diff_ax_snapshots(prev_snapshot, snapshot)
        if effective_cache is not None:
            effective_cache.parent.mkdir(parents=True, exist_ok=True)
            effective_cache.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        result: dict[str, Any] = {
            "mode": "delta",
            "source": source,
            "udid": resolved_udid,
            "count": snapshot["count"],
            "truncated": snapshot["truncated"],
            **diff_payload,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return result

    if effective_cache is not None:
        effective_cache.parent.mkdir(parents=True, exist_ok=True)
        effective_cache.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    return snapshot


def cmd_open_url(url: str, *, udid: str | None = None, device_name: str = DEFAULT_DEVICE_NAME) -> dict[str, Any]:
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("url must be non-empty")
    target_udid = _resolve_target_udid(udid, device_name)
    _run(["xcrun", "simctl", "openurl", target_udid, cleaned])
    result = {"ok": True, "udid": target_udid, "url": cleaned}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def cmd_tap(x: int, y: int, *, udid: str | None = None, device_name: str = DEFAULT_DEVICE_NAME) -> dict[str, Any]:
    target_udid = _resolve_target_udid(udid, device_name)
    backend = "idb"
    if shutil.which("idb"):
        _run(["idb", "ui", "tap", "--udid", target_udid, str(x), str(y)], timeout=10.0)
    elif sys.platform == "darwin" and shutil.which("osascript"):
        backend = "osascript"
        script = (
            'tell application "Simulator" to activate\n'
            'tell application "System Events" to tell process "Simulator" to click at {'
            f"{int(x)}, {int(y)}"
            "}"
        )
        _run(["osascript", "-e", script], timeout=10.0)
    else:
        raise RuntimeError("No simulator tap backend available (install idb or run on macOS).")
    result = {"ok": True, "udid": target_udid, "x": int(x), "y": int(y), "backend": backend}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def cmd_type(text: str, *, udid: str | None = None, device_name: str = DEFAULT_DEVICE_NAME) -> dict[str, Any]:
    target_udid = _resolve_target_udid(udid, device_name)
    backend = "idb"
    if shutil.which("idb"):
        _run(["idb", "ui", "text", "--udid", target_udid, text], timeout=10.0)
    else:
        backend = "simctl_pbcopy"
        _run(["xcrun", "simctl", "pbcopy", target_udid], input_text=text, timeout=10.0)
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = (
                'tell application "Simulator" to activate\n'
                'tell application "System Events" to keystroke "v" using command down'
            )
            _run(["osascript", "-e", script], check=False, timeout=10.0)
    result = {"ok": True, "udid": target_udid, "length": len(text), "backend": backend}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def cmd_walkthrough(
    *,
    scheme: str = DEFAULT_SCHEME,
    device_name: str = DEFAULT_DEVICE_NAME,
    derived_data: Path = DEFAULT_DERIVED_DATA,
    bundle_id: str | None = None,
    output_dir: Path = DEFAULT_WALKTHROUGH_DIR,
    deeplink: str = DEFAULT_WALKTHROUGH_DEEPLINK,
    skip_build: bool = False,
    max_nodes: int = DEFAULT_AX_MAX_NODES,
) -> dict[str, Any]:
    """Boot Simulator, launch Looper, capture screenshot + AX-tree, exercise looper://share deeplink, report JSON."""
    output_dir.mkdir(parents=True, exist_ok=True)
    app_path = find_built_app(derived_data) if skip_build else cmd_build(
        scheme=scheme, device_name=device_name, derived_data=derived_data
    )
    device = cmd_boot(device_name)
    udid = str(device["udid"])
    _, resolved_bundle_id, pid = cmd_launch(
        udid=udid,
        app_path=app_path,
        derived_data=derived_data,
        bundle_id=bundle_id,
    )
    if pid is None:
        raise RuntimeError(f"simctl launch did not report a PID for {resolved_bundle_id}")

    time.sleep(2.0)
    if not _is_pid_alive(pid):
        raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) crashed after launch")

    initial_shot = cmd_screenshot(output_dir / "01_launch.png", udid=udid)
    raw_before, source_before = capture_raw_ax_tree(udid, max_nodes=max_nodes)
    ax_before = normalize_ax_tree(raw_before, max_nodes=max_nodes)
    ax_before["source"] = source_before
    ax_before_path = output_dir / "01_ax_tree.json"
    ax_before_path.write_text(json.dumps(ax_before, ensure_ascii=False, indent=2), encoding="utf-8")

    _run(["xcrun", "simctl", "openurl", udid, deeplink])
    time.sleep(1.5)
    if not _is_pid_alive(pid):
        raise RuntimeError(f"App process {resolved_bundle_id} (pid={pid}) crashed after deeplink {deeplink}")

    after_shot = cmd_screenshot(output_dir / "02_share_deeplink.png", udid=udid)
    raw_after, source_after = capture_raw_ax_tree(udid, max_nodes=max_nodes)
    ax_after = normalize_ax_tree(raw_after, max_nodes=max_nodes)
    ax_after["source"] = source_after
    ax_delta = diff_ax_snapshots(ax_before, ax_after)
    ax_delta_path = output_dir / "02_ax_delta.json"
    ax_delta_path.write_text(json.dumps(ax_delta, ensure_ascii=False, indent=2), encoding="utf-8")

    report = {
        "ok": True,
        "device": device["name"],
        "udid": udid,
        "bundle_id": resolved_bundle_id,
        "pid": pid,
        "deeplink": deeplink,
        "initial_screenshot": str(initial_shot),
        "deeplink_screenshot": str(after_shot),
        "ax_snapshot_path": str(ax_before_path),
        "ax_delta_path": str(ax_delta_path),
        "ax_source": source_before,
        "ax_node_count": ax_before["count"],
        "ax_truncated": ax_before["truncated"],
        "ax_delta_summary": {
            "added": len(ax_delta["added"]),
            "removed": len(ax_delta["removed"]),
            "changed": len(ax_delta["changed"]),
            "unchanged_count": ax_delta["unchanged_count"],
        },
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Mode M iOS Simulator verification & AX-tree driver for Looper.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Generate Xcode project via xcodegen and build for iOS Simulator.")
    p_build.add_argument("--scheme", default=DEFAULT_SCHEME)
    p_build.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_build.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_build.add_argument("--configuration", default="Debug")

    p_boot = sub.add_parser("boot", help="Find and boot an available iOS Simulator.")
    p_boot.add_argument("--device", default=DEFAULT_DEVICE_NAME)

    p_launch = sub.add_parser("launch", help="Install and launch built Looper.app in iOS Simulator.")
    p_launch.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_launch.add_argument("--udid", default=None)
    p_launch.add_argument("--app", type=Path, default=None)
    p_launch.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_launch.add_argument("--bundle-id", default=None)
    p_launch.add_argument("--deeplink", default=None, help="Optional looper:// deeplink to open after launch.")

    p_shot = sub.add_parser("screenshot", help="Capture PNG screenshot of booted iOS Simulator.")
    p_shot.add_argument("output", type=Path)
    p_shot.add_argument("--udid", default=None)

    p_smoke = sub.add_parser("smoke", help="End-to-end build, boot, launch, >3s liveness check, and screenshot.")
    p_smoke.add_argument("--scheme", default=DEFAULT_SCHEME)
    p_smoke.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_smoke.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_smoke.add_argument("--bundle-id", default=None)
    p_smoke.add_argument("--deeplink", default=None)
    p_smoke.add_argument("--output", type=Path, default=DEFAULT_SMOKE_OUTPUT)
    p_smoke.add_argument("--stay-alive-seconds", type=float, default=3.5)

    p_ax = sub.add_parser("ax-tree", help="Capture normalized @e1..@eN Simulator AX-tree (optional --delta diff).")
    p_ax.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_ax.add_argument("--udid", default=None)
    p_ax.add_argument("--max-nodes", type=int, default=DEFAULT_AX_MAX_NODES)
    p_ax.add_argument("--delta", action="store_true", help="Emit incremental diff against cached snapshot.")
    p_ax.add_argument("--cache", type=Path, default=None, help="Cache file path for snapshot persistence/delta.")
    p_ax.add_argument("--raw-file", type=Path, default=None, help="Optional raw AX JSON file for offline testing.")

    p_url = sub.add_parser("open-url", help="Open a URL or looper:// deeplink inside the iOS Simulator.")
    p_url.add_argument("url")
    p_url.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_url.add_argument("--udid", default=None)

    p_tap = sub.add_parser("tap", help="Tap screen coordinates (x, y) in the iOS Simulator.")
    p_tap.add_argument("x", type=int)
    p_tap.add_argument("y", type=int)
    p_tap.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_tap.add_argument("--udid", default=None)

    p_type = sub.add_parser("type", help="Type text into the focused field in the iOS Simulator.")
    p_type.add_argument("text")
    p_type.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_type.add_argument("--udid", default=None)

    p_walk = sub.add_parser("walkthrough", help="Run full Mode M Simulator launch, AX-tree, and looper://share walkthrough.")
    p_walk.add_argument("--scheme", default=DEFAULT_SCHEME)
    p_walk.add_argument("--device", default=DEFAULT_DEVICE_NAME)
    p_walk.add_argument("--derived-data", type=Path, default=DEFAULT_DERIVED_DATA)
    p_walk.add_argument("--bundle-id", default=None)
    p_walk.add_argument("--output-dir", type=Path, default=DEFAULT_WALKTHROUGH_DIR)
    p_walk.add_argument("--deeplink", default=DEFAULT_WALKTHROUGH_DEEPLINK)
    p_walk.add_argument("--skip-build", action="store_true")
    p_walk.add_argument("--max-nodes", type=int, default=DEFAULT_AX_MAX_NODES)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "build":
            cmd_build(
                scheme=args.scheme,
                device_name=args.device,
                derived_data=args.derived_data,
                configuration=args.configuration,
            )
        elif args.command == "boot":
            cmd_boot(args.device)
        elif args.command == "launch":
            cmd_launch(
                udid=args.udid,
                device_name=args.device,
                app_path=args.app,
                derived_data=args.derived_data,
                bundle_id=args.bundle_id,
                deeplink=args.deeplink,
            )
        elif args.command == "screenshot":
            cmd_screenshot(args.output, udid=args.udid)
        elif args.command == "smoke":
            cmd_smoke(
                scheme=args.scheme,
                device_name=args.device,
                derived_data=args.derived_data,
                bundle_id=args.bundle_id,
                deeplink=args.deeplink,
                output_path=args.output,
                stay_alive_seconds=args.stay_alive_seconds,
            )
        elif args.command == "ax-tree":
            cmd_ax_tree(
                udid=args.udid,
                device_name=args.device,
                max_nodes=args.max_nodes,
                delta=args.delta,
                cache_path=args.cache,
                raw_file=args.raw_file,
            )
        elif args.command == "open-url":
            cmd_open_url(args.url, udid=args.udid, device_name=args.device)
        elif args.command == "tap":
            cmd_tap(args.x, args.y, udid=args.udid, device_name=args.device)
        elif args.command == "type":
            cmd_type(args.text, udid=args.udid, device_name=args.device)
        elif args.command == "walkthrough":
            cmd_walkthrough(
                scheme=args.scheme,
                device_name=args.device,
                derived_data=args.derived_data,
                bundle_id=args.bundle_id,
                output_dir=args.output_dir,
                deeplink=args.deeplink,
                skip_build=args.skip_build,
                max_nodes=args.max_nodes,
            )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
