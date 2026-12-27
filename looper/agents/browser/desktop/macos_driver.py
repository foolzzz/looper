"""Native macOS AX/CG desktop driver backed by a single resident Swift helper process.

Compiles ``native/macos_ax_helper.swift`` lazily into ``<state_dir>/bin/looper-desktop-helper``
(mode ``0o700``), cached by the SHA-256 digest of the Swift source with symlink hardening and
atomic replacement. Runs at most one resident child process for the lifetime of ``DesktopService``
with bounded stdout read deadlines, a daemon stderr drain thread to prevent pipe deadlocks, and
lock-free ``force_reset()`` so priority ``stop`` can never wedge behind a blocked helper call.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import os
import plistlib
import select
import shutil
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

HELPER_SOURCE = Path(__file__).resolve().parent / "native" / "macos_ax_helper.swift"
HELPER_BINARY_NAME = "looper-desktop-helper"
HELPER_HASH_NAME = "looper-desktop-helper.sha256"
DEFAULT_HELPER_APP_BUNDLE_ID = "com.looper.desktop"
HELPER_APP_NAME = "LooperDesktopHelper.app"
DEFAULT_IPC_TIMEOUT_S = 15.0


def default_helper_app_dir() -> Path:
    """Stable macOS application bundle location for TCC-persistent helper signing."""
    return Path.home() / "Library" / "Application Support" / "Looper" / HELPER_APP_NAME


class DesktopUnavailableError(RuntimeError):
    """Raised when the native macOS desktop driver cannot serve a request."""

    def __init__(self, message: str, *, health: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = "desktop_unavailable"
        self.health = dict(health or {})


def helper_source_sha256(source_path: Path = HELPER_SOURCE) -> str:
    return hashlib.sha256(source_path.read_bytes()).hexdigest()


def _write_atomic_text(path: Path, text: str, mode: int = 0o600) -> None:
    if path.is_symlink():
        path.unlink(missing_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, mode)
    try:
        os.fchmod(fd, mode)
        raw = text.encode("utf-8")
        written = 0
        while written < len(raw):
            n = os.write(fd, raw[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp, path)


def compile_macos_helper(
    state_dir: str | Path,
    *,
    source_path: Path = HELPER_SOURCE,
    swiftc: str = "/usr/bin/swiftc",
    force: bool = False,
    timeout_s: float = 120.0,
) -> Path:
    """Compile ``macos_ax_helper.swift`` into ``<state_dir>/bin/looper-desktop-helper`` (0700)."""
    if sys.platform != "darwin":
        raise DesktopUnavailableError(
            "native macOS desktop helper requires darwin",
            health={"platform": sys.platform, "accessibility_trusted": False, "screen_recording_trusted": False},
        )
    if not source_path.is_file() or source_path.is_symlink():
        raise DesktopUnavailableError(f"Swift helper source missing or unsafe: {source_path}")
    if not Path(swiftc).exists():
        raise DesktopUnavailableError(f"swiftc compiler not found: {swiftc}")

    state_root = Path(state_dir)
    if state_root.is_symlink():
        raise DesktopUnavailableError(f"refusing symlink state_dir: {state_root}")
    bin_dir = state_root / "bin"
    if bin_dir.is_symlink():
        raise DesktopUnavailableError(f"refusing symlink bin_dir: {bin_dir}")

    bin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(bin_dir, 0o700)
    binary = bin_dir / HELPER_BINARY_NAME
    hash_file = bin_dir / HELPER_HASH_NAME

    if binary.is_symlink():
        binary.unlink(missing_ok=True)
    if hash_file.is_symlink():
        hash_file.unlink(missing_ok=True)

    digest = helper_source_sha256(source_path)

    if not force and binary.is_file() and not binary.is_symlink() and hash_file.is_file() and not hash_file.is_symlink():
        try:
            if hash_file.read_text(encoding="utf-8").strip() == digest:
                os.chmod(binary, 0o700)
                return binary
        except OSError:
            pass

    tmp_binary = bin_dir / f".{HELPER_BINARY_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    cmd = [
        swiftc,
        "-O",
        str(source_path),
        "-o",
        str(tmp_binary),
        "-framework",
        "Foundation",
        "-framework",
        "ApplicationServices",
        "-framework",
        "CoreGraphics",
        "-framework",
        "AppKit",
        "-framework",
        "ImageIO",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        tmp_binary.unlink(missing_ok=True)
        raise DesktopUnavailableError(f"failed to invoke swiftc: {exc}") from exc

    if proc.returncode != 0:
        tmp_binary.unlink(missing_ok=True)
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise DesktopUnavailableError(f"swiftc compilation failed ({proc.returncode}): {stderr[:400]}")

    if tmp_binary.is_symlink():
        tmp_binary.unlink(missing_ok=True)
        raise DesktopUnavailableError("compiled output unexpectedly became a symlink")
    os.chmod(tmp_binary, 0o700)
    os.replace(tmp_binary, binary)
    _write_atomic_text(hash_file, digest + "\n", mode=0o600)
    return binary


def package_signed_helper_app(
    state_dir: str | Path,
    *,
    app_dir: str | Path | None = None,
    bundle_id: str = DEFAULT_HELPER_APP_BUNDLE_ID,
    sign_identity: str | None = None,
    source_path: Path = HELPER_SOURCE,
    swiftc: str = "/usr/bin/swiftc",
    codesign: str = "/usr/bin/codesign",
    force: bool = False,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Package the compiled Swift helper into a stable signed ``.app`` bundle for macOS TCC persistence."""
    binary = compile_macos_helper(
        state_dir,
        source_path=source_path,
        swiftc=swiftc,
        force=force,
        timeout_s=timeout_s,
    )
    resolved_app = Path(app_dir).expanduser() if app_dir is not None else default_helper_app_dir()
    if resolved_app.is_symlink():
        raise DesktopUnavailableError(f"refusing symlink helper app_dir: {resolved_app}")

    contents_dir = resolved_app / "Contents"
    macos_dir = contents_dir / "MacOS"
    macos_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    target_bin = macos_dir / HELPER_BINARY_NAME
    if target_bin.is_symlink():
        target_bin.unlink(missing_ok=True)
    tmp_bin = macos_dir / f".{HELPER_BINARY_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    shutil.copy2(binary, tmp_bin)
    os.chmod(tmp_bin, 0o755)
    os.replace(tmp_bin, target_bin)

    info_plist: dict[str, Any] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": HELPER_BINARY_NAME,
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "LooperDesktopHelper",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSBackgroundOnly": True,
        "LSUIElement": True,
    }
    plist_xml = plistlib.dumps(info_plist, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")
    _write_atomic_text(contents_dir / "Info.plist", plist_xml, mode=0o644)

    identity = (
        sign_identity.strip()
        if isinstance(sign_identity, str) and sign_identity.strip()
        else os.environ.get("LOOPER_DESKTOP_SIGN_IDENTITY", "").strip() or "-"
    )
    signed = False
    sign_error: str | None = None
    if Path(codesign).exists():
        cmd = [codesign, "--force", "--sign", identity, "--identifier", bundle_id, str(resolved_app)]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30.0, check=False)
            signed = proc.returncode == 0
            if not signed:
                sign_error = (proc.stderr or proc.stdout or "").strip()[:300]
        except (OSError, subprocess.SubprocessError) as exc:
            sign_error = str(exc)

    binary_sha256 = hashlib.sha256(target_bin.read_bytes()).hexdigest()
    return {
        "app_path": str(resolved_app),
        "executable_path": str(target_bin),
        "bundle_id": bundle_id,
        "signed": signed,
        "sign_identity": identity,
        "binary_sha256": binary_sha256,
        "source_sha256": helper_source_sha256(source_path),
        "sign_error": sign_error,
    }


def inspect_helper_signature(
    target_path: str | Path,
    *,
    codesign: str = "/usr/bin/codesign",
) -> dict[str, Any]:
    """Inspect binary/bundle presence, SHA-256 digest, and macOS code signature metadata."""
    path = Path(target_path).expanduser()
    exists = path.exists() and not path.is_symlink()
    result: dict[str, Any] = {
        "path": str(path),
        "exists": exists,
        "signed": False,
        "identifier": None,
        "authority": [],
        "sha256": None,
    }
    if not exists:
        return result

    bin_path = path / "Contents" / "MacOS" / HELPER_BINARY_NAME if path.is_dir() else path
    if bin_path.is_file() and not bin_path.is_symlink():
        try:
            result["sha256"] = hashlib.sha256(bin_path.read_bytes()).hexdigest()
        except OSError:
            pass
    info_plist_path = path / "Contents" / "Info.plist" if path.is_dir() else None
    if info_plist_path is not None and info_plist_path.is_file():
        try:
            plist_data = plistlib.loads(info_plist_path.read_bytes())
            if isinstance(plist_data.get("CFBundleIdentifier"), str):
                result["plist_bundle_id"] = plist_data["CFBundleIdentifier"]
        except Exception:
            pass

    if sys.platform == "darwin" and Path(codesign).exists():
        try:
            proc = subprocess.run(
                [codesign, "-dv", "--verbose=2", str(path)],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
            if proc.returncode == 0:
                result["signed"] = True
            authorities: list[str] = []
            for line in combined.splitlines():
                if line.startswith("Identifier="):
                    result["identifier"] = line.split("=", 1)[1].strip()
                elif line.startswith("Authority="):
                    authorities.append(line.split("=", 1)[1].strip())
                elif line.startswith("Signature="):
                    result["signature_type"] = line.split("=", 1)[1].strip()
            result["authority"] = authorities
        except (OSError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc)
    return result


def _drain_stderr(stream: Any, ring: collections.deque[str]) -> None:
    try:
        for line in stream:
            ring.append(line.rstrip("\r\n")[:300])
    except Exception:
        pass


class MacOSDesktopDriver:
    """Resident macOS AX/CG desktop driver communicating over single-line JSON stdio."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        swiftc: str = "/usr/bin/swiftc",
        source_path: Path = HELPER_SOURCE,
        extra_browser_bundle_ids: Iterable[str] = (),
        takeover_idle_threshold_s: float = 0.5,
        ipc_timeout_s: float = DEFAULT_IPC_TIMEOUT_S,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.swiftc = swiftc
        self.source_path = source_path
        self.extra_browser_bundle_ids = tuple(extra_browser_bundle_ids)
        self.takeover_idle_threshold_s = float(takeover_idle_threshold_s)
        self.ipc_timeout_s = float(ipc_timeout_s)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._active_proc: subprocess.Popen[str] | None = None
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=32)
        self._binary: Path | None = None

    def compile(self, *, force: bool = False) -> Path:
        self._binary = compile_macos_helper(
            self.state_dir,
            source_path=self.source_path,
            swiftc=self.swiftc,
            force=force,
        )
        return self._binary

    def self_check(self, *, timeout_s: float = 10.0) -> dict[str, Any]:
        """Run one-shot ``--self-check`` without prompting for TCC or touching the GUI."""
        if sys.platform != "darwin":
            return {
                "ok": False,
                "status": "unsupported_platform",
                "platform": sys.platform,
                "accessibility_trusted": False,
                "screen_recording_trusted": False,
            }
        binary = self.compile()
        proc = subprocess.run(
            [str(binary), "--self-check"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode != 0:
            raise DesktopUnavailableError(f"helper --self-check failed ({proc.returncode}): {proc.stderr.strip()}")
        try:
            payload = json.loads(proc.stdout.strip())
        except ValueError as exc:
            raise DesktopUnavailableError("helper --self-check returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise DesktopUnavailableError("helper --self-check returned non-object JSON")
        return payload

    def start(self) -> None:
        """Start the single resident Swift helper process if not already running."""
        if sys.platform != "darwin":
            return
        with self._lock:
            self._ensure_running_locked()

    def force_reset(self) -> None:
        """Lock-free emergency kill for a wedged resident helper (called from priority stop)."""
        proc = self._active_proc
        self._active_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def close(self) -> None:
        """Shut down the resident helper process cleanly."""
        with self._lock:
            proc = self._proc
            self._proc = None
            self._active_proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(json.dumps({"id": "shutdown", "op": "shutdown", "params": {}}) + "\n")
                proc.stdin.flush()
                proc.wait(timeout=2.0)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                proc.kill()

    def _ensure_running_locked(self) -> subprocess.Popen[str]:
        if sys.platform != "darwin":
            raise DesktopUnavailableError(
                "macOS desktop driver is unavailable on this platform",
                health={"platform": sys.platform, "accessibility_trusted": False, "screen_recording_trusted": False},
            )
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        binary = (
            self._binary
            if (self._binary is not None and self._binary.is_file() and not self._binary.is_symlink())
            else self.compile()
        )
        proc = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._proc = proc
        self._active_proc = proc
        if proc.stderr is not None:
            t = threading.Thread(
                target=_drain_stderr,
                args=(proc.stderr, self._stderr_tail),
                name="desktop-helper-stderr",
                daemon=True,
            )
            t.start()
        return proc

    def _call(
        self,
        op: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        req_id = uuid.uuid4().hex[:12]
        line = json.dumps({"id": req_id, "op": op, "params": dict(params or {})}, ensure_ascii=True)
        deadline = self.ipc_timeout_s if timeout_s is None else float(timeout_s)
        with self._lock:
            proc = self._ensure_running_locked()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(line + "\n")
                proc.stdin.flush()
                ready, _, _ = select.select([proc.stdout], [], [], deadline)
                if not ready:
                    proc.kill()
                    self._proc = None
                    self._active_proc = None
                    raise DesktopUnavailableError(f"desktop helper timed out on {op}")
                raw = proc.stdout.readline()
            except DesktopUnavailableError:
                raise
            except (OSError, ValueError) as exc:
                self._proc = None
                self._active_proc = None
                raise DesktopUnavailableError(f"desktop helper IPC failed: {exc}") from exc
        if not raw:
            with self._lock:
                self._proc = None
                self._active_proc = None
            raise DesktopUnavailableError("desktop helper exited unexpectedly")
        try:
            resp = json.loads(raw)
        except ValueError as exc:
            raise DesktopUnavailableError("desktop helper returned malformed JSON") from exc
        if not isinstance(resp, dict):
            raise DesktopUnavailableError("desktop helper returned non-object response")
        if not resp.get("ok"):
            code = str(resp.get("code") or "desktop_unavailable")
            err = str(resp.get("error") or code)
            if code == "desktop_unavailable":
                raise DesktopUnavailableError(err)
            raise RuntimeError(f"{code}: {err}")
        result = resp.get("result")
        return dict(result) if isinstance(result, dict) else {}

    def health(self) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {
                "status": "unsupported_platform",
                "platform": sys.platform,
                "driver": "macos",
                "accessibility_trusted": False,
                "screen_recording_trusted": False,
            }
        try:
            data = self._call("health", timeout_s=5.0)
            data["driver"] = "macos"
            return data
        except DesktopUnavailableError as exc:
            return {
                "status": "unavailable",
                "platform": sys.platform,
                "driver": "macos",
                "accessibility_trusted": False,
                "screen_recording_trusted": False,
                "error": str(exc),
            }

    def list_windows(self, *, extra_browser_bundle_ids: Iterable[str] = ()) -> list[dict[str, Any]]:
        extras = sorted({*self.extra_browser_bundle_ids, *extra_browser_bundle_ids})
        data = self._call("list_windows", {"extra_browser_bundle_ids": extras})
        windows = data.get("windows")
        return list(windows) if isinstance(windows, list) else []

    def hit_test(
        self,
        x: float,
        y: float,
        *,
        extra_browser_bundle_ids: Iterable[str] = (),
    ) -> dict[str, Any] | None:
        extras = sorted({*self.extra_browser_bundle_ids, *extra_browser_bundle_ids})
        data = self._call("hit_test", {"x": float(x), "y": float(y), "extra_browser_bundle_ids": extras})
        win = data.get("window")
        return dict(win) if isinstance(win, dict) else None

    def observe(
        self,
        bundle_id: str,
        window_id: int | None = None,
        *,
        pid: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "bundle_id": bundle_id,
            "extra_browser_bundle_ids": list(self.extra_browser_bundle_ids),
        }
        if window_id is not None:
            params["window_id"] = int(window_id)
        if pid is not None:
            params["pid"] = int(pid)
        return self._call("observe", params)

    def get_app_state(
        self,
        bundle_id: str,
        window_id: int | None = None,
        *,
        pid: int | None = None,
        max_depth: int = 6,
        max_nodes: int = 200,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "bundle_id": bundle_id,
            "max_depth": int(max_depth),
            "max_nodes": int(max_nodes),
            "extra_browser_bundle_ids": list(self.extra_browser_bundle_ids),
        }
        if window_id is not None:
            params["window_id"] = int(window_id)
        if pid is not None:
            params["pid"] = int(pid)
        return self._call("get_app_state", params)

    def reread_element(
        self,
        bundle_id: str,
        window_id: int,
        ref: str,
        *,
        pid: int | None = None,
    ) -> dict[str, Any] | None:
        params: dict[str, Any] = {"bundle_id": bundle_id, "window_id": int(window_id), "ref": ref}
        if pid is not None:
            params["pid"] = int(pid)
        data = self._call("reread_element", params)
        if not data.get("found"):
            return None
        el = data.get("element")
        return dict(el) if isinstance(el, dict) else None

    def screenshot(
        self,
        *,
        bundle_id: str | None = None,
        window_id: int | None = None,
        exclude_window_ids: Iterable[int] = (),
        mask_rects: Iterable[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "exclude_window_ids": [int(w) for w in exclude_window_ids],
            "mask_rects": [dict(r) for r in mask_rects],
            "extra_browser_bundle_ids": list(self.extra_browser_bundle_ids),
        }
        if bundle_id is not None:
            params["bundle_id"] = bundle_id
        if window_id is not None:
            params["window_id"] = int(window_id)
        data = self._call("screenshot", params)
        if isinstance(data.get("png_base64"), str):
            data["png_bytes"] = base64.b64decode(data["png_base64"])
        return data

    def act(self, action: Mapping[str, Any]) -> dict[str, Any]:
        params = dict(action)
        params.setdefault("extra_browser_bundle_ids", list(self.extra_browser_bundle_ids))
        return self._call("act", params)

    def release_inputs(self) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {"released": False}
        try:
            return self._call("release_inputs", timeout_s=0.4)
        except Exception:
            self.force_reset()
            return {"released": False}

    def operator_took_over(
        self,
        target_window: Mapping[str, Any] | None = None,
        *,
        foreground: bool = False,
    ) -> bool:
        del target_window
        if not foreground or sys.platform != "darwin":
            return False
        try:
            data = self._call("idle_seconds", timeout_s=2.0)
            idle = float(data.get("idle_seconds", 999.0))
            return idle < self.takeover_idle_threshold_s
        except Exception:
            return False
