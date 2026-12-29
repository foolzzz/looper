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
HELPER_ICON_SOURCE = Path(__file__).resolve().parent / "native" / "AppIcon.icns"
HELPER_ICON_NAME = "AppIcon.icns"
HELPER_BINARY_NAME = "looper-desktop-helper"
HELPER_APP_NAME = "Looper Computer Use.app"
HELPER_EXECUTABLE_NAME = "Looper Computer Use"
HELPER_HASH_NAME = "Looper Computer Use.sha256"
HELPER_BUNDLE_ID = "com.looper.desktop"
SIGN_IDENTITY_ENV = "LOOPER_DESKTOP_SIGN_IDENTITY"
BUNDLED_APP_ENV = "LOOPER_COMPUTER_USE_APP"
DEFAULT_INSTALLED_APP_BUNDLE = Path("/Applications/Looper.app/Contents/Resources") / HELPER_APP_NAME
DEFAULT_IPC_TIMEOUT_S = 15.0


class DesktopUnavailableError(RuntimeError):
    """Raised when the native macOS desktop driver cannot serve a request."""

    def __init__(self, message: str, *, health: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = "desktop_unavailable"
        self.health = dict(health or {})


def helper_source_sha256(source_path: Path = HELPER_SOURCE) -> str:
    return hashlib.sha256(source_path.read_bytes()).hexdigest()


def _resolve_icon_source(icon_path: Path | None = None) -> Path | None:
    if icon_path is not None:
        return icon_path if icon_path.is_file() and not icon_path.is_symlink() else None
    if HELPER_ICON_SOURCE.is_file() and not HELPER_ICON_SOURCE.is_symlink():
        return HELPER_ICON_SOURCE
    repo_fallback = Path(__file__).resolve().parents[4] / "desktop" / "assets" / "icon.icns"
    if repo_fallback.is_file() and not repo_fallback.is_symlink():
        return repo_fallback
    return None


def helper_bundle_sha256(
    source_path: Path = HELPER_SOURCE,
    *,
    icon_path: Path | None = None,
    bundle_id: str = HELPER_BUNDLE_ID,
    sign_identity: str | None = None,
) -> str:
    """Compute a deterministic digest covering Swift source, AppIcon, Info.plist, and signing identity."""
    hasher = hashlib.sha256()
    hasher.update(b"swift:")
    hasher.update(source_path.read_bytes())
    resolved_icon = _resolve_icon_source(icon_path)
    hasher.update(b"\nicon:")
    if resolved_icon is not None:
        hasher.update(resolved_icon.read_bytes())
    hasher.update(b"\nplist:")
    hasher.update(_render_helper_info_plist(bundle_id=bundle_id, include_icon=(resolved_icon is not None)))
    identity = (sign_identity or os.environ.get(SIGN_IDENTITY_ENV) or "-").strip() or "-"
    hasher.update(f"\nidentity:{identity}\n".encode("utf-8"))
    return hasher.hexdigest()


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


def desktop_app_bundle_path(state_dir: str | Path) -> Path:
    """Path to ``<state_dir>/bin/Looper Computer Use.app``."""
    return Path(state_dir) / "bin" / HELPER_APP_NAME


def desktop_app_executable_path(state_dir: str | Path) -> Path:
    """Path to ``<state_dir>/bin/Looper Computer Use.app/Contents/MacOS/Looper Computer Use``."""
    return desktop_app_bundle_path(state_dir) / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME


def _is_valid_app_bundle(bundle_dir: Path) -> bool:
    if not bundle_dir.is_dir() or bundle_dir.is_symlink():
        return False
    exe = bundle_dir / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    return exe.is_file() and not exe.is_symlink()


def resolve_bundled_app_bundle(
    bundled_app_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the pre-built ``Looper Computer Use.app`` bundled inside ``Looper.app``, if present.

    Priority:
    1. Explicit ``bundled_app_path`` argument (used by callers/tests);
    2. ``LOOPER_COMPUTER_USE_APP`` environment variable (set by packaged Electron from
       ``process.resourcesPath`` or by tests; ``none``/``disabled`` forces headless fallback);
    3. Default installed ``/Applications/Looper.app/Contents/Resources/Looper Computer Use.app``.
    """
    if bundled_app_path is not None:
        raw = str(bundled_app_path).strip()
        if not raw or raw.lower() in {"none", "disabled", "off", "0"}:
            return None
        candidate = Path(raw).expanduser()
        return candidate if _is_valid_app_bundle(candidate) else None

    active_env = os.environ if env is None else env
    env_override = active_env.get(BUNDLED_APP_ENV)
    if env_override is not None:
        raw = env_override.strip()
        if not raw or raw.lower() in {"none", "disabled", "off", "0"}:
            return None
        candidate = Path(raw).expanduser()
        return candidate if _is_valid_app_bundle(candidate) else None

    if _is_valid_app_bundle(DEFAULT_INSTALLED_APP_BUNDLE):
        return DEFAULT_INSTALLED_APP_BUNDLE
    return None


def resolve_desktop_app_bundle(
    state_dir: str | Path,
    *,
    bundled_app_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Resolve ``Looper Computer Use.app`` with App-Bundle-First priority.

    Returns ``(bundle_path, is_bundled)``. Prefers the bundle shipped inside
    ``Looper.app/Contents/Resources/`` and falls back to ``<state_dir>/bin/``
    only for headless CLI installs.
    """
    bundled = resolve_bundled_app_bundle(bundled_app_path, env=env)
    if bundled is not None:
        return bundled, True
    return desktop_app_bundle_path(state_dir), False


def resolve_desktop_app_executable(
    state_dir: str | Path,
    *,
    bundled_app_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    """Resolve the ``Looper Computer Use`` executable with App-Bundle-First priority."""
    bundle, is_bundled = resolve_desktop_app_bundle(
        state_dir,
        bundled_app_path=bundled_app_path,
        env=env,
    )
    return bundle / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME, is_bundled


def default_helper_bundle_path(state_dir: str | Path | None = None) -> Path:
    """Stable macOS `.app` bundle location so TCC permissions survive helper restarts."""
    root = Path(state_dir).expanduser() if state_dir is not None else (Path.home() / ".looper" / "desktop-service")
    return desktop_app_bundle_path(root)


def _render_helper_info_plist(
    *,
    bundle_id: str = HELPER_BUNDLE_ID,
    executable_name: str = HELPER_EXECUTABLE_NAME,
    display_name: str = HELPER_EXECUTABLE_NAME,
    include_icon: bool = True,
) -> bytes:
    payload: dict[str, Any] = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleDisplayName": display_name,
        "CFBundleExecutable": executable_name,
        "CFBundleIdentifier": bundle_id,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": display_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSUIElement": True,
    }
    if include_icon:
        payload["CFBundleIconFile"] = Path(HELPER_ICON_NAME).stem
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _sign_path_if_available(
    target: Path,
    *,
    bundle_id: str = HELPER_BUNDLE_ID,
    sign_identity: str | None = None,
    codesign: str = "/usr/bin/codesign",
    deep: bool = False,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Apply a stable code signature (developer identity or designated ad-hoc identifier)."""
    identity = (sign_identity or os.environ.get(SIGN_IDENTITY_ENV) or "-").strip() or "-"
    if sys.platform != "darwin" or not Path(codesign).exists():
        return {"signed": False, "identity": identity, "skipped": True}
    cmd = [codesign, "--force"]
    if deep:
        cmd.append("--deep")
    cmd.extend([
        "--sign",
        identity,
        "--identifier",
        bundle_id,
        str(target),
    ])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"signed": False, "identity": identity, "error": str(exc)}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        return {"signed": False, "identity": identity, "error": detail}
    return {"signed": True, "identity": identity, "bundle_id": bundle_id}


def _resolve_bundle_executable(bundle_dir: Path) -> Path:
    info_plist = bundle_dir / "Contents" / "Info.plist"
    if info_plist.is_file() and not info_plist.is_symlink():
        try:
            data = plistlib.loads(info_plist.read_bytes())
            exe_name = data.get("CFBundleExecutable")
            if isinstance(exe_name, str) and exe_name.strip():
                candidate = bundle_dir / "Contents" / "MacOS" / exe_name.strip()
                if candidate.exists():
                    return candidate
        except Exception:
            pass
    preferred = bundle_dir / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
    if preferred.exists():
        return preferred
    return bundle_dir / "Contents" / "MacOS" / HELPER_BINARY_NAME


def inspect_code_signature(
    target: str | Path,
    *,
    codesign: str = "/usr/bin/codesign",
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Inspect code signature identity, identifier, and SHA-256 digest of a helper binary or bundle."""
    path = Path(target)
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists() and not path.is_symlink(),
        "signed": False,
        "identifier": None,
        "authority": None,
        "cdhash": None,
        "sha256": None,
    }
    if not result["exists"]:
        return result

    bin_path = _resolve_bundle_executable(path) if path.is_dir() else path
    if bin_path.is_file() and not bin_path.is_symlink():
        try:
            result["sha256"] = hashlib.sha256(bin_path.read_bytes()).hexdigest()
        except OSError:
            pass

    if sys.platform != "darwin" or not Path(codesign).exists():
        return result

    try:
        proc = subprocess.run(
            [codesign, "-dv", "--verbose=2", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result["error"] = str(exc)
        return result

    combined = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    if proc.returncode != 0:
        result["error"] = combined.strip()[:300]
        return result

    result["signed"] = True
    for line in combined.splitlines():
        text = line.strip()
        if text.startswith("Identifier="):
            result["identifier"] = text.split("=", 1)[1].strip()
        elif text.startswith("Authority=") and result["authority"] is None:
            result["authority"] = text.split("=", 1)[1].strip()
        elif text.startswith("CDHash="):
            result["cdhash"] = text.split("=", 1)[1].strip()
        elif text.startswith("Signature=") and result["authority"] is None:
            result["authority"] = text.split("=", 1)[1].strip()
    return result


def ensure_signed_helper_bundle(
    binary_path: str | Path,
    *,
    bundle_path: str | Path | None = None,
    bundle_id: str = HELPER_BUNDLE_ID,
    icon_path: Path | None = None,
    sign_identity: str | None = None,
    codesign: str = "/usr/bin/codesign",
) -> Path:
    """Wrap a compiled helper binary into a signed ``Looper Computer Use.app`` bundle."""
    src = Path(binary_path)
    if not src.is_file() or src.is_symlink():
        raise DesktopUnavailableError(f"helper binary missing or unsafe: {src}")
    app_dir = Path(bundle_path) if bundle_path is not None else default_helper_bundle_path()
    if app_dir.is_symlink():
        raise DesktopUnavailableError(f"refusing symlink bundle path: {app_dir}")
    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    resources_dir = contents_dir / "Resources"
    for d in (app_dir, contents_dir, macos_dir, resources_dir):
        if d.is_symlink():
            raise DesktopUnavailableError(f"refusing symlink bundle subdir: {d}")
    macos_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    resources_dir.mkdir(parents=True, exist_ok=True, mode=0o755)

    dst_bin = macos_dir / HELPER_EXECUTABLE_NAME
    if dst_bin.is_symlink():
        dst_bin.unlink(missing_ok=True)
    if src.resolve() != dst_bin.resolve() if dst_bin.exists() else True:
        tmp_bin = macos_dir / f".{HELPER_EXECUTABLE_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        shutil.copy2(src, tmp_bin)
        os.chmod(tmp_bin, 0o700)
        os.replace(tmp_bin, dst_bin)
    else:
        os.chmod(dst_bin, 0o700)

    resolved_icon = _resolve_icon_source(icon_path)
    if resolved_icon is not None:
        dst_icon = resources_dir / HELPER_ICON_NAME
        if dst_icon.is_symlink():
            dst_icon.unlink(missing_ok=True)
        tmp_icon = resources_dir / f".{HELPER_ICON_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        shutil.copy2(resolved_icon, tmp_icon)
        os.chmod(tmp_icon, 0o644)
        os.replace(tmp_icon, dst_icon)

    info_plist = contents_dir / "Info.plist"
    _write_atomic_text(
        info_plist,
        _render_helper_info_plist(
            bundle_id=bundle_id,
            include_icon=(resolved_icon is not None),
        ).decode("utf-8"),
        mode=0o644,
    )
    _sign_path_if_available(
        app_dir,
        bundle_id=bundle_id,
        sign_identity=sign_identity,
        codesign=codesign,
        deep=True,
    )
    return app_dir


def compile_macos_helper(
    state_dir: str | Path,
    *,
    source_path: Path = HELPER_SOURCE,
    icon_path: Path | None = None,
    swiftc: str = "/usr/bin/swiftc",
    codesign: str = "/usr/bin/codesign",
    sign_identity: str | None = None,
    bundle_id: str = HELPER_BUNDLE_ID,
    force: bool = False,
    timeout_s: float = 120.0,
) -> Path:
    """Compile and sign ``Looper Computer Use.app`` under ``<state_dir>/bin/``.

    Idempotent: hashes Swift source + AppIcon.icns + Info.plist + sign identity and skips
    recompilation/re-signing when unchanged so macOS TCC ``cdhash`` grants stay intact.
    Returns the executable path inside the ``.app`` bundle.
    """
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

    app_dir = desktop_app_bundle_path(state_root)
    executable = desktop_app_executable_path(state_root)
    hash_file = bin_dir / HELPER_HASH_NAME

    if app_dir.is_symlink():
        app_dir.unlink(missing_ok=True)
    if executable.is_symlink():
        executable.unlink(missing_ok=True)
    if hash_file.is_symlink():
        hash_file.unlink(missing_ok=True)

    digest = helper_bundle_sha256(
        source_path,
        icon_path=icon_path,
        bundle_id=bundle_id,
        sign_identity=sign_identity,
    )

    if (
        not force
        and app_dir.is_dir()
        and not app_dir.is_symlink()
        and executable.is_file()
        and not executable.is_symlink()
        and (app_dir / "Contents" / "Info.plist").is_file()
        and hash_file.is_file()
        and not hash_file.is_symlink()
    ):
        try:
            if hash_file.read_text(encoding="utf-8").strip() == digest:
                os.chmod(executable, 0o700)
                return executable
        except OSError:
            pass

    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    resources_dir = contents_dir / "Resources"
    for d in (app_dir, contents_dir, macos_dir, resources_dir):
        if d.is_symlink():
            raise DesktopUnavailableError(f"refusing symlink bundle path: {d}")
    macos_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    resources_dir.mkdir(parents=True, exist_ok=True, mode=0o755)

    tmp_binary = macos_dir / f".{HELPER_EXECUTABLE_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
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
    os.replace(tmp_binary, executable)

    resolved_icon = _resolve_icon_source(icon_path)
    if resolved_icon is not None:
        dst_icon = resources_dir / HELPER_ICON_NAME
        if dst_icon.is_symlink():
            dst_icon.unlink(missing_ok=True)
        tmp_icon = resources_dir / f".{HELPER_ICON_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        shutil.copy2(resolved_icon, tmp_icon)
        os.chmod(tmp_icon, 0o644)
        os.replace(tmp_icon, dst_icon)

    _write_atomic_text(
        contents_dir / "Info.plist",
        _render_helper_info_plist(
            bundle_id=bundle_id,
            include_icon=(resolved_icon is not None),
        ).decode("utf-8"),
        mode=0o644,
    )
    _sign_path_if_available(
        app_dir,
        bundle_id=bundle_id,
        sign_identity=sign_identity,
        codesign=codesign,
        deep=True,
    )
    _write_atomic_text(hash_file, digest + "\n", mode=0o600)
    return executable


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
        if not force:
            bundled = resolve_bundled_app_bundle()
            if bundled is not None:
                self._binary = bundled / "Contents" / "MacOS" / HELPER_EXECUTABLE_NAME
                return self._binary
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

    def request_permissions(self) -> dict[str, Any]:
        if sys.platform != "darwin":
            return {
                "ok": False,
                "prompted": False,
                "status": "unsupported_platform",
                "platform": sys.platform,
                "driver": "macos",
                "accessibility_trusted": False,
                "screen_recording_trusted": False,
            }
        try:
            data = self._call("request_permissions", timeout_s=5.0)
            data["driver"] = "macos"
            return data
        except DesktopUnavailableError as exc:
            return {
                "ok": False,
                "prompted": False,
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
