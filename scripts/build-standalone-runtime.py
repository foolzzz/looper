#!/usr/bin/env python3
"""Build a self-contained macOS arm64 standalone runtime bundle for Looper.app.

Produces ``<output>/`` containing:
  - ``python/``: relocatable Python 3.11 + ``looper`` and core runtime deps
  - ``postgres/``: pruned, dylib-relocated PostgreSQL 17/18 server & backup tools
  - ``manifest.json``: bundle metadata and content digest

Every Mach-O binary and shared library is audited with ``otool -L`` and
``lipo -archs`` so no host-specific paths (``/opt/homebrew``, ``/usr/local``,
``/Users/``) leak into the packaged app. Finally, the script copies the bundle
into a temporary path containing spaces and executes an isolated ``env -i``
smoke check covering ``looper``, ``looper-edit``, ``initdb``, ``pg_ctl``,
``pg_isready``, ``pg_dump``, and ``pg_restore``.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PINS_PATH = REPO_ROOT / "desktop" / "scripts" / "standalone-pins.json"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "desktop" / "build" / "runtime-bundle"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "looper-standalone"

MACH_O_MAGICS = (
    b"\xfe\xed\xfa\xce",  # MH_MAGIC
    b"\xce\xfa\xed\xfe",  # MH_CIGAM
    b"\xfe\xed\xfa\xcf",  # MH_MAGIC_64
    b"\xcf\xfa\xed\xfe",  # MH_CIGAM_64
    b"\xca\xfe\xba\xbe",  # FAT_MAGIC
    b"\xbe\xba\xfe\xca",  # FAT_CIGAM
)

PG_KEEP_BINS = (
    "postgres",
    "initdb",
    "pg_ctl",
    "pg_dump",
    "pg_restore",
    "pg_isready",
    "psql",
)

FORBIDDEN_INSTALL_PREFIXES = (
    "/opt/homebrew/",
    "/usr/local/",
    "/Users/",
    "/private/tmp/",
    "/tmp/",
)

ALLOWED_SYSTEM_PREFIXES = (
    "/usr/lib/",
    "/System/Library/",
)

PYTHON_PRUNE_DIRS = (
    "include",
    "share",
    "lib/pkgconfig",
    "lib/python3.11/test",
    "lib/python3.11/tkinter",
    "lib/python3.11/turtledemo",
    "lib/python3.11/idlelib",
    "lib/python3.11/ensurepip",
    "lib/python3.11/lib2to3",
)

FORBIDDEN_TEST_PACKAGES = ("pytest", "playwright", "ruff")

WRAPPER_TEMPLATES = {
    "looper": (
        "#!/bin/sh\n"
        'SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'exec "$SCRIPT_DIR/python3" -m looper.cli "$@"\n'
    ),
    "loopercli": (
        "#!/bin/sh\n"
        'SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'exec "$SCRIPT_DIR/python3" -m looper.loopercli "$@"\n'
    ),
    "looper-edit": (
        "#!/bin/sh\n"
        'SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"\n'
        'exec "$SCRIPT_DIR/python3" -m looper.file_edit "$@"\n'
    ),
}


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        capture_output=capture,
        check=False,
    )
    if result.returncode != 0:
        detail = ""
        if capture:
            detail = f"\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(cmd)}{detail}")
    return result


def is_mach_o(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            header = fh.read(4)
        return header in MACH_O_MAGICS
    except OSError:
        return False


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_verified(url: str, dest: Path, expected_sha256: str) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        actual = sha256_file(dest)
        if actual == expected_sha256:
            print(f"[cache hit] {dest.name}")
            return dest
        print(f"[cache mismatch] re-downloading {dest.name} (got {actual[:12]}...)")
        dest.unlink()

    print(f"[download] {url}")
    tmp = dest.with_suffix(dest.suffix + f".part.{os.getpid()}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "looper-standalone-builder/1"})
        with urllib.request.urlopen(req, timeout=180) as resp, tmp.open("wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)
        actual = sha256_file(tmp)
        if expected_sha256 and actual != expected_sha256:
            raise RuntimeError(
                f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
            )
        tmp.replace(dest)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return dest


def safe_extract_tar(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest.resolve()
    with tarfile.open(archive, "r:*") as tf:
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if not (target == dest_resolved or dest_resolved in target.parents):
                raise RuntimeError(f"Unsafe tar member path: {member.name}")
    tar_bin = shutil.which("tar")
    if tar_bin:
        _run([tar_bin, "-xf", str(archive), "-C", str(dest)], capture=True)
        return
    with tarfile.open(archive, "r:*") as tf:
        tf.extractall(dest, filter="tar")


def parse_otool_deps(otool_output: str) -> list[str]:
    deps: list[str] = []
    for line in otool_output.splitlines():
        if not line or not line[0].isspace():
            # Header line (including secondary architecture headers in universal2 binaries)
            continue
        stripped = line.strip()
        if not stripped or stripped.endswith(":"):
            continue
        dep = stripped.split(" (", 1)[0].strip()
        if dep and dep not in deps:
            deps.append(dep)
    return deps


def list_otool_deps(binary: Path) -> list[str]:
    out = _run(["/usr/bin/otool", "-L", str(binary)], capture=True).stdout
    return parse_otool_deps(out)


def list_rpaths(binary: Path) -> list[str]:
    out = _run(["/usr/bin/otool", "-l", str(binary)], capture=True).stdout
    rpaths: list[str] = []
    lines = out.splitlines()
    for idx, line in enumerate(lines):
        if "cmd LC_RPATH" in line:
            for sub in lines[idx + 1 : idx + 6]:
                match = re.search(r"path\s+(.+?)\s+\(offset", sub)
                if match:
                    rpaths.append(match.group(1).strip())
                    break
    return rpaths


def is_allowed_dep(dep: str) -> bool:
    if dep.startswith(ALLOWED_SYSTEM_PREFIXES):
        return True
    if dep.startswith(("@loader_path/", "@executable_path/", "@rpath/")):
        return True
    return False


def _audit_one_mach_o(path: Path, root: Path, expected_arch: str) -> list[str]:
    violations: list[str] = []
    rel = path.relative_to(root)

    # Check architecture
    archs = _run(["/usr/bin/lipo", "-archs", str(path)], capture=True).stdout.strip().split()
    if expected_arch not in archs:
        violations.append(f"{rel}: expected arch {expected_arch}, got {archs}")

    # Check linked dylibs
    deps = list_otool_deps(path)
    for idx, dep in enumerate(deps):
        # First entry of a .dylib/.so is its own LC_ID_DYLIB
        if idx == 0 and (path.suffix in (".dylib", ".so") or ".dylib" in path.name):
            if any(dep.startswith(prefix) for prefix in FORBIDDEN_INSTALL_PREFIXES):
                violations.append(f"{rel}: forbidden install id {dep}")
            continue
        if any(dep.startswith(prefix) for prefix in FORBIDDEN_INSTALL_PREFIXES):
            violations.append(f"{rel}: forbidden dependency {dep}")
        elif not is_allowed_dep(dep):
            violations.append(f"{rel}: non-system dependency {dep}")
        elif dep.startswith("@loader_path/"):
            resolved = (path.parent / dep.removeprefix("@loader_path/")).resolve()
            if not resolved.exists():
                violations.append(f"{rel}: broken @loader_path dependency {dep} -> {resolved}")

    # Check LC_RPATH for leaked host directories
    for rpath in list_rpaths(path):
        if any(rpath.startswith(prefix) for prefix in FORBIDDEN_INSTALL_PREFIXES):
            violations.append(f"{rel}: forbidden LC_RPATH {rpath}")
    return violations


def audit_mach_o_tree(root: Path, *, expected_arch: str = "arm64") -> list[str]:
    """Return a list of audit violation messages (empty == pass)."""
    skip_suffixes = {
        ".py", ".pyc", ".pyo", ".pyi", ".txt", ".json", ".md", ".rst", ".html",
        ".css", ".js", ".mjs", ".cjs", ".ts", ".sql", ".toml", ".yaml", ".yml",
        ".svg", ".png", ".ico", ".pem", ".crt", ".conf", ".sample", ".bki",
    }
    candidates = [
        p for p in sorted(root.rglob("*"))
        if p.suffix.lower() not in skip_suffixes and is_mach_o(p)
    ]
    if not candidates:
        return [f"No Mach-O binaries found under {root}"]

    violations: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for item_violations in pool.map(lambda p: _audit_one_mach_o(p, root, expected_arch), candidates):
            violations.extend(item_violations)
    return violations


def adhoc_resign(path: Path) -> None:
    _run(["/usr/bin/codesign", "--force", "--sign", "-", str(path)], capture=True)


def make_writable(path: Path) -> None:
    mode = path.stat().st_mode
    if not (mode & stat.S_IWUSR):
        path.chmod(mode | stat.S_IWUSR)


def prepare_python(
    pins: dict,
    out_python: Path,
    *,
    cache_dir: Path,
    python_tarball: Path | None,
    wheel_path: Path,
) -> str:
    py_pin = pins["python"]
    if python_tarball is not None:
        tar_path = python_tarball
    else:
        tar_path = download_verified(
            py_pin["url"],
            cache_dir / py_pin["filename"],
            py_pin["sha256"],
        )

    extract_tmp = out_python.parent / f".py-extract-{os.getpid()}"
    if extract_tmp.exists():
        shutil.rmtree(extract_tmp)
    try:
        safe_extract_tar(tar_path, extract_tmp)
        extracted_root = extract_tmp / "python"
        if not extracted_root.is_dir():
            raise RuntimeError(f"Expected python/ top directory in {tar_path}")
        if out_python.exists():
            shutil.rmtree(out_python)
        extracted_root.rename(out_python)
    finally:
        if extract_tmp.exists():
            shutil.rmtree(extract_tmp, ignore_errors=True)

    # Remove unneeded stdlib modules and headers
    for rel in PYTHON_PRUNE_DIRS:
        target = out_python / rel
        if target.exists():
            shutil.rmtree(target)

    python_bin = out_python / "bin" / "python3"
    if not python_bin.exists():
        raise RuntimeError(f"Missing python3 executable at {python_bin}")

    # Install looper wheel + core runtime dependencies only (never test extra)
    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("`uv` is required on PATH to install looper into the standalone Python")

    print(f"[python] Installing {wheel_path.name} and core dependencies via uv...")
    _run(
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(python_bin),
            str(wheel_path),
        ],
        cwd=REPO_ROOT,
    )

    # Verify forbidden test dependencies did not sneak in
    site_packages = next((out_python / "lib").glob("python*/site-packages"))
    for pkg in FORBIDDEN_TEST_PACKAGES:
        if any(site_packages.glob(f"{pkg}*")):
            raise RuntimeError(f"Forbidden test package '{pkg}' was installed into standalone bundle")

    # Replace entry-point console scripts with relocatable POSIX sh wrappers
    bin_dir = out_python / "bin"
    for name, content in WRAPPER_TEMPLATES.items():
        script = bin_dir / name
        if script.exists() or script.is_symlink():
            script.unlink()
        script.write_text(content, encoding="utf-8")
        script.chmod(0o755)

    # Remove pip/wheel/other stale console scripts with hardcoded shebangs
    for item in list(bin_dir.iterdir()):
        if item.name in (*WRAPPER_TEMPLATES.keys(), "python", "python3", "python3.11"):
            continue
        if item.is_file() and not is_mach_o(item):
            item.unlink()

    # Pre-compile bytecode in parallel for faster cold startup
    _run([str(python_bin), "-m", "compileall", "-q", "-j", "0", str(site_packages)], capture=True)

    ver_out = _run(
        [str(python_bin), "-c", "import platform; print(platform.python_version())"],
        capture=True,
    ).stdout.strip()
    print(f"[python] Ready: Python {ver_out}")
    return ver_out


def build_looper_wheel(dest_dir: Path, *, skip_web_build: bool = False) -> tuple[Path, str]:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(pyproject["project"]["version"])

    dashboard_index = REPO_ROOT / "looper" / "web" / "dashboard" / "index.html"
    if not skip_web_build and not dashboard_index.is_file():
        if not (REPO_ROOT / "web" / "node_modules").is_dir():
            print("[web] Installing web dependencies...")
            web_env = {**os.environ, "NODE_USE_SYSTEM_CA": "1"}
            _run(["npm", "--prefix", "web", "install", "--no-audit", "--no-fund"], cwd=REPO_ROOT, env=web_env)
        print("[web] Staging dashboard assets...")
        _run(["npm", "--prefix", "web", "run", "build"], cwd=REPO_ROOT)
        _run(["bash", "scripts/stage-dashboard.sh"], cwd=REPO_ROOT)

    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("`uv` is required on PATH to build the looper wheel")

    print(f"[wheel] Building looper {version} wheel...")
    _run([uv_bin, "build", "--wheel", "--out-dir", str(dest_dir)], cwd=REPO_ROOT)
    wheels = sorted(dest_dir.glob("looper-*.whl"))
    if not wheels:
        raise RuntimeError(f"No looper wheel produced under {dest_dir}")
    return wheels[-1], version


def _find_pg_source_root(extracted_dir: Path) -> Path:
    if (extracted_dir / "bin" / "postgres").is_file():
        return extracted_dir
    for candidate in extracted_dir.iterdir():
        if candidate.is_dir() and (candidate / "bin" / "postgres").is_file():
            return candidate
    raise RuntimeError(f"Could not locate bin/postgres inside {extracted_dir}")


def _resolve_dylib_source(
    dep: str,
    binary: Path,
    search_dirs: list[Path],
    origin_dir: Path | None = None,
) -> Path | None:
    if dep.startswith("@loader_path/"):
        tail = dep.removeprefix("@loader_path/")
        candidates = [binary.parent / tail]
        if origin_dir is not None:
            candidates.append(origin_dir / tail)
        for directory in search_dirs:
            candidates.append(directory / Path(tail).name)
        for cand in candidates:
            resolved = cand.resolve()
            if resolved.is_file():
                return resolved
    elif dep.startswith("@executable_path/"):
        tail = dep.removeprefix("@executable_path/")
        for base in (binary.parent, *([origin_dir] if origin_dir else []), *search_dirs):
            cand = (base / tail).resolve()
            if cand.is_file():
                return cand
    elif dep.startswith("@rpath/"):
        name = dep.removeprefix("@rpath/")
        for directory in (*([origin_dir] if origin_dir else []), *search_dirs):
            cand = directory / name
            if cand.is_file():
                return cand.resolve()
    else:
        cand = Path(dep)
        if cand.is_file():
            return cand.resolve()
        basename = Path(dep).name
        for directory in (*([origin_dir] if origin_dir else []), *search_dirs):
            alt = directory / basename
            if alt.is_file():
                return alt.resolve()
    return None


def relocate_postgres_dylibs(out_pg: Path, source_pg: Path) -> None:
    """Bundle all non-system dylibs into out_pg/lib/ and rewrite Mach-O paths."""
    out_lib = out_pg / "lib"
    out_lib.mkdir(parents=True, exist_ok=True)

    search_dirs: list[Path] = [
        out_lib,
        out_lib / "postgresql",
        source_pg / "lib",
        source_pg / "lib" / "postgresql",
    ]
    for extra in (Path("/opt/homebrew/lib"), Path("/usr/local/lib")):
        if extra.is_dir():
            search_dirs.append(extra)

    # Queue of Mach-O files inside out_pg to inspect & relocate
    seen: set[Path] = set()
    origin_dirs: dict[Path, Path] = {}
    queue: list[Path] = [p for p in sorted(out_pg.rglob("*")) if is_mach_o(p)]
    modified: set[Path] = set()

    while queue:
        current = queue.pop(0)
        if current in seen:
            continue
        seen.add(current)

        deps = list_otool_deps(current)
        rel_to_lib = os.path.relpath(out_lib, current.parent)
        make_writable(current)

        # Fix install_name (LC_ID_DYLIB) for shared libraries inside out_pg
        if current.suffix in (".dylib", ".so") or ".dylib" in current.name:
            desired_id = f"@loader_path/{current.name}"
            if deps and deps[0] != desired_id:
                _run(["/usr/bin/install_name_tool", "-id", desired_id, str(current)], capture=True)
                modified.add(current)

        for idx, dep in enumerate(deps):
            if idx == 0 and (current.suffix in (".dylib", ".so") or ".dylib" in current.name):
                continue
            if dep.startswith(ALLOWED_SYSTEM_PREFIXES):
                continue

            basename = Path(dep).name
            dest_dylib = out_lib / basename
            if not dest_dylib.exists():
                src_dylib = _resolve_dylib_source(
                    dep, current, search_dirs, origin_dir=origin_dirs.get(current)
                )
                if src_dylib is None:
                    raise RuntimeError(f"Unable to locate dylib '{dep}' required by {current}")
                shutil.copy2(src_dylib, dest_dylib)
                make_writable(dest_dylib)
                origin_dirs[dest_dylib] = src_dylib.parent
                if src_dylib.parent not in search_dirs:
                    search_dirs.append(src_dylib.parent)
                queue.append(dest_dylib)

            desired_ref = f"@loader_path/{rel_to_lib}/{basename}"
            desired_ref = desired_ref.replace("/./", "/")
            if dep != desired_ref:
                _run(
                    ["/usr/bin/install_name_tool", "-change", dep, desired_ref, str(current)],
                    capture=True,
                )
                modified.add(current)

        # Strip forbidden LC_RPATH entries
        for rpath in list_rpaths(current):
            if any(rpath.startswith(prefix) for prefix in FORBIDDEN_INSTALL_PREFIXES):
                _run(["/usr/bin/install_name_tool", "-delete_rpath", rpath, str(current)], capture=True)
                modified.add(current)

    # Re-sign all modified Mach-O files so Apple Silicon kernel accepts them immediately
    for path in sorted(modified):
        adhoc_resign(path)


def prepare_postgres(
    pins: dict,
    out_pg: Path,
    *,
    cache_dir: Path,
    pg_prefix: Path | None,
    pg_tarball: Path | None,
) -> tuple[str, int]:
    pg_pin = pins["postgres"]

    tmp_ctx = None
    try:
        if pg_prefix is not None:
            source_pg = pg_prefix.resolve()
            if not (source_pg / "bin" / "postgres").is_file():
                raise RuntimeError(f"--pg-prefix does not contain bin/postgres: {source_pg}")
        else:
            tar_path = (
                pg_tarball
                if pg_tarball is not None
                else download_verified(
                    pg_pin["url"],
                    cache_dir / pg_pin["filename"],
                    pg_pin["sha256"],
                )
            )
            tmp_ctx = tempfile.TemporaryDirectory(prefix="looper-pg-extract-")
            tmp_root = Path(tmp_ctx.name)
            safe_extract_tar(tar_path, tmp_root)
            source_pg = _find_pg_source_root(tmp_root)

        if out_pg.exists():
            shutil.rmtree(out_pg)
        (out_pg / "bin").mkdir(parents=True)
        (out_pg / "lib").mkdir(parents=True)
        (out_pg / "share").mkdir(parents=True)

        # Copy whitelisted binaries
        for name in PG_KEEP_BINS:
            src = source_pg / "bin" / name
            if not src.is_file():
                raise RuntimeError(f"Missing PostgreSQL binary {src}")
            shutil.copy2(src.resolve(), out_pg / "bin" / name)

        # Copy PostgreSQL extension modules (.so) — needed for plpgsql, encoding conversions, snowball
        src_pkglib = source_pg / "lib" / "postgresql"
        if not src_pkglib.is_dir():
            src_pkglib = source_pg / "lib"
        dst_pkglib = out_pg / "lib" / "postgresql"
        dst_pkglib.mkdir(parents=True, exist_ok=True)
        for item in sorted(src_pkglib.iterdir()):
            if item.is_file() and (item.suffix == ".so" or item.name.startswith("libpq.")):
                if item.name.startswith("libpq."):
                    shutil.copy2(item.resolve(), out_pg / "lib" / item.name)
                else:
                    shutil.copy2(item.resolve(), dst_pkglib / item.name)

        # Copy libpq and bundled libs from source_pg/lib if present
        for item in sorted((source_pg / "lib").iterdir()):
            if item.is_file() and (".dylib" in item.name):
                dest = out_pg / "lib" / item.name
                if not dest.exists():
                    shutil.copy2(item.resolve(), dest)

        # Copy share/postgresql (or share/ directly for tarballs that put postgres.bki under share/)
        src_share = source_pg / "share" / "postgresql"
        dst_share = out_pg / "share" / "postgresql"
        if src_share.is_dir():
            shutil.copytree(src_share, dst_share, symlinks=False)
        elif (source_pg / "share" / "postgres.bki").is_file():
            # theseus-rs / standard PG layouts place postgres.bki directly in share/
            shutil.copytree(source_pg / "share", out_pg / "share", dirs_exist_ok=True, symlinks=False)
        else:
            raise RuntimeError(f"Could not locate PostgreSQL share directory under {source_pg}")

        # Remove docs/man/locale bloat from share if present
        for bloat in ("doc", "man", "locale"):
            for candidate in (out_pg / "share" / bloat, out_pg / "share" / "postgresql" / bloat):
                if candidate.is_dir():
                    shutil.rmtree(candidate)

        print("[postgres] Relocating dylibs...")
        relocate_postgres_dylibs(out_pg, source_pg)

        ver_out = _run([str(out_pg / "bin" / "postgres"), "--version"], capture=True).stdout.strip()
        match = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", ver_out)
        if not match:
            raise RuntimeError(f"Unable to parse postgres --version output: {ver_out}")
        major = int(match.group(1))
        version_str = ".".join(part for part in match.groups() if part is not None)
        print(f"[postgres] Ready: PostgreSQL {version_str} (major {major})")
        return version_str, major
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_offline_smoke_test(bundle_dir: Path) -> None:
    """Copy bundle to a path with spaces and verify under minimal env -i."""
    print("[smoke] Running isolated space-path offline smoke check...")
    with tempfile.TemporaryDirectory(prefix="looper space smoke ") as tmp:
        tmp_root = Path(tmp)
        copied = tmp_root / "Application Support" / "Looper" / "runtime-bundle"
        copied.parent.mkdir(parents=True, exist_ok=True)
        cp_res = subprocess.run(["/bin/cp", "-cR", str(bundle_dir), str(copied)], capture_output=True)
        if cp_res.returncode != 0:
            if copied.exists():
                shutil.rmtree(copied)
            shutil.copytree(bundle_dir, copied, symlinks=True)

        clean_home = tmp_root / "clean home"
        clean_home.mkdir()
        env = {
            "HOME": str(clean_home),
            "PATH": "/usr/bin:/bin",
            "LC_ALL": "en_US.UTF-8",
            "LANG": "en_US.UTF-8",
        }

        py_bin = copied / "python" / "bin"
        pg_bin = copied / "postgres" / "bin"

        # Verify Python & entry wrappers
        _run([str(py_bin / "looper"), "--version"], env=env, capture=True)
        edit_res = subprocess.run(
            [str(py_bin / "looper-edit")],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        if "usage: looper-edit" not in (edit_res.stdout + edit_res.stderr):
            raise RuntimeError(
                f"looper-edit wrapper smoke failed (rc={edit_res.returncode}): {edit_res.stderr}"
            )
        _run([str(py_bin / "python3"), "-I", "-S", "-c", "import sys; print(sys.executable)"], env=env, capture=True)
        _run(
            [str(py_bin / "python3"), "-c", "import asyncpg, cryptography, looper; print(looper.__version__)"],
            env=env,
            capture=True,
        )

        # Verify PostgreSQL initdb -> start -> pg_isready -> pg_dump -> pg_restore -> stop
        pgdata = tmp_root / "Application Support" / "Looper" / "pgdata"
        pwfile = tmp_root / "pwfile"
        pwfile.write_text("smoke-test-password-1234567890\n", encoding="utf-8")
        pwfile.chmod(0o600)

        _run(
            [
                str(pg_bin / "initdb"),
                "-D",
                str(pgdata),
                "-U",
                "looper",
                "--encoding=UTF8",
                "--auth=scram-sha-256",
                f"--pwfile={pwfile}",
                "--no-instructions",
            ],
            env=env,
            capture=True,
        )

        port = _pick_free_loopback_port()
        log_file = tmp_root / "pg.log"
        pg_opts = f"-h 127.0.0.1 -p {port} -k ''"
        _run(
            [str(pg_bin / "pg_ctl"), "-D", str(pgdata), "-l", str(log_file), "-o", pg_opts, "start"],
            env=env,
            capture=True,
        )
        try:
            _run(
                [str(pg_bin / "pg_isready"), "-h", "127.0.0.1", "-p", str(port), "-U", "looper"],
                env=env,
                capture=True,
            )
            dump_file = tmp_root / "smoke.dump"
            dump_env = {**env, "PGPASSWORD": "smoke-test-password-1234567890"}
            _run(
                [
                    str(pg_bin / "pg_dump"),
                    "--format=custom",
                    "-h",
                    "127.0.0.1",
                    "-p",
                    str(port),
                    "-U",
                    "looper",
                    "-f",
                    str(dump_file),
                    "postgres",
                ],
                env=dump_env,
                capture=True,
            )
            _run([str(pg_bin / "pg_restore"), "--list", str(dump_file)], env=env, capture=True)
        finally:
            _run(
                [str(pg_bin / "pg_ctl"), "-D", str(pgdata), "-m", "fast", "stop"],
                env=env,
                capture=True,
            )

    print("[smoke] Passed: relocatable Python + PostgreSQL verified in space-containing path with env -i")


def compute_tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if rel == "manifest.json":
            continue
        if path.is_symlink():
            h.update(f"L:{rel}:{os.readlink(path)}\n".encode("utf-8"))
        elif path.is_file():
            h.update(f"F:{rel}:{sha256_file(path)}\n".encode("utf-8"))
    return h.hexdigest()


def build_bundle(args: argparse.Namespace) -> Path:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise RuntimeError(
            f"Standalone macOS bundle build requires Darwin arm64 (got {platform.system()} {platform.machine()})"
        )

    pins = json.loads(Path(args.pins).read_text(encoding="utf-8"))
    out_dir = Path(args.output).resolve()
    cache_dir = Path(args.cache_dir).resolve()

    staging = out_dir.parent / f".{out_dir.name}.staging.{os.getpid()}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    try:
        with tempfile.TemporaryDirectory(prefix="looper-wheel-") as wheel_tmp:
            wheel_path, looper_version = build_looper_wheel(
                Path(wheel_tmp), skip_web_build=args.skip_web_build
            )
            python_version = prepare_python(
                pins,
                staging / "python",
                cache_dir=cache_dir,
                python_tarball=Path(args.python_tarball).resolve() if args.python_tarball else None,
                wheel_path=wheel_path,
            )

        pg_version, pg_major = prepare_postgres(
            pins,
            staging / "postgres",
            cache_dir=cache_dir,
            pg_prefix=Path(args.pg_prefix).resolve() if args.pg_prefix else None,
            pg_tarball=Path(args.pg_tarball).resolve() if args.pg_tarball else None,
        )

        print("[audit] Scanning all Mach-O binaries for host path leaks and architecture...")
        violations = audit_mach_o_tree(staging, expected_arch="arm64")
        if violations:
            formatted = "\n  - ".join(violations[:40])
            raise RuntimeError(f"Mach-O audit failed ({len(violations)} issues):\n  - {formatted}")
        print("[audit] Passed: 0 host path leaks, 100% arm64")

        if not args.skip_smoke:
            run_offline_smoke_test(staging)

        content_sha256 = compute_tree_digest(staging)
        bundle_id = f"{looper_version}-pg{pg_version}-{content_sha256[:8]}"
        manifest = {
            "schemaVersion": 1,
            "bundleId": bundle_id,
            "looperVersion": looper_version,
            "pythonVersion": python_version,
            "postgresVersion": pg_version,
            "postgresMajor": pg_major,
            "arch": "arm64",
            "builtAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "contentSha256": content_sha256,
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

        if out_dir.exists():
            shutil.rmtree(out_dir)
        staging.rename(out_dir)
        print(f"[done] Standalone runtime bundle written to {out_dir} (bundleId={bundle_id})")
        return out_dir
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pins", default=str(DEFAULT_PINS_PATH), help="Path to standalone-pins.json")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT_DIR), help="Output runtime-bundle directory")
    parser.add_argument(
        "--cache-dir",
        default=os.environ.get("LOOPER_STANDALONE_CACHE_DIR", str(DEFAULT_CACHE_DIR)),
        help="Cache directory for downloaded Python/PostgreSQL archives",
    )
    parser.add_argument("--python-tarball", default=None, help="Override local python-build-standalone tar.gz")
    parser.add_argument("--pg-tarball", default=None, help="Override local PostgreSQL tar.gz")
    parser.add_argument(
        "--pg-prefix",
        default=None,
        help="Use a local PostgreSQL installation prefix (e.g. /opt/homebrew/opt/postgresql@18) instead of downloading",
    )
    parser.add_argument("--skip-web-build", action="store_true", help="Skip checking/building web dashboard assets")
    parser.add_argument("--skip-smoke", action="store_true", help="Skip isolated space-path offline smoke test")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    build_bundle(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
