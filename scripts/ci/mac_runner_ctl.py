#!/usr/bin/env python3
"""Provision and control an isolated local macOS GitHub Actions runner (`mac-looper`).

This script manages a user-scoped LaunchAgent that executes GitHub's official
`actions-runner` inside a scrubbed environment and sandboxed `$HOME`, coupled
with two repository variables (`MAC_RUNNER_ONLINE` and `MAC_RUNNER_CAP`) so a
maintainer can toggle hybrid macOS CI routing on or off immediately.

Subcommands:
    install     Download (if needed), register, copy this script into the
                install directory, load the LaunchAgent, and enable routing.
    start       Ensure the LaunchAgent is running and set MAC_RUNNER_ONLINE=1.
    stop        Set MAC_RUNNER_ONLINE=0 first, then unload the LaunchAgent.
    status      Inspect local LaunchAgent state and (with --repo) GitHub state.
    run-wrapped Internal LaunchAgent entrypoint that scrubs the environment
                and execs `<install-dir>/run.sh`.
    uninstall   Set MAC_RUNNER_ONLINE=0, unload LaunchAgent, deregister the
                runner from GitHub, and remove the plist.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import platform
import plistlib
import pwd
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

LAUNCHD_LABEL = "com.looper.github-mac-runner"
RUNNER_LABEL = "mac-looper"
VAR_ONLINE = "MAC_RUNNER_ONLINE"
VAR_CAP = "MAC_RUNNER_CAP"

DEFAULT_INSTALL_DIR = Path.home() / ".local" / "share" / "looper-mac-runner"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "looper-mac-runner"
DEFAULT_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

CURATED_PATH_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SYSTEM_PYTHON = Path("/usr/bin/python3")


def validate_repo(repo: str) -> str:
    """Validate `<owner>/<repo>` format and fail fast on malformed input."""
    cleaned = repo.strip()
    if not _REPO_RE.match(cleaned):
        raise ValueError(f"Invalid --repo value {repo!r}: expected '<owner>/<repo>'")
    return cleaned


def default_runner_name(hostname: str | None = None) -> str:
    """Build a sanitized `mac-looper-<host>` runner name (<= 64 chars)."""
    raw = socket.gethostname() if hostname is None else hostname
    short = raw.split(".", 1)[0].lower()
    slug = re.sub(r"[^a-z0-9-]+", "-", short)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if not slug:
        slug = "host"
    name = f"{RUNNER_LABEL}-{slug}"[:64].rstrip("-")
    return name


def runner_arch(machine: str | None = None) -> tuple[str, str]:
    """Return `(release_asset_arch, github_label_arch)` for this macOS host."""
    raw = (platform.machine() if machine is None else machine).lower()
    if raw in ("arm64", "aarch64"):
        return ("osx-arm64", "ARM64")
    if raw in ("x86_64", "amd64"):
        return ("osx-x64", "X64")
    raise ValueError(f"Unsupported macOS architecture: {raw!r}")


def toolcache_arch(machine: str | None = None) -> str:
    """Return `@actions/tool-cache` architecture name (`arm64` or `x64`)."""
    asset_arch, _ = runner_arch(machine)
    return "arm64" if asset_arch == "osx-arm64" else "x64"


def stable_python_executable(system_python: Path = _SYSTEM_PYTHON) -> str:
    """Prefer macOS's stable `/usr/bin/python3` over an ephemeral worktree venv."""
    if system_python.exists() and os.access(str(system_python), os.X_OK):
        return str(system_python)
    return sys.executable


def _resolve_user(user: str | None = None) -> str:
    if user:
        return user
    uid = os.getuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        try:
            resolved = getpass.getuser()
            if resolved:
                return resolved
        except (KeyError, OSError):
            pass
        return f"uid-{uid}"


def _mkdir_0700(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)


def ensure_sandbox_dirs(cache_dir: Path) -> dict[str, Path]:
    """Create and tighten (`0700`) all isolated cache/sandbox directories."""
    resolved = cache_dir.expanduser().resolve()
    dirs = {
        "cache": resolved,
        "sandbox_home": resolved / "sandbox-home",
        "xdg_config": resolved / "sandbox-home" / ".config",
        "tmp": resolved / "tmp",
        "work": resolved / "work",
        "toolcache": resolved / "work" / "_tool",
        "xdg_cache": resolved / "xdg-cache",
        "uv_cache": resolved / "uv-cache",
        "uv_python": resolved / "uv-python",
        "logs": resolved / "logs",
    }
    for path in dirs.values():
        _mkdir_0700(path)
    return dirs


def detect_developer_dir(source_env: Mapping[str, str] | None = None) -> str | None:
    """Return `DEVELOPER_DIR` from env or `xcode-select -p` when available."""
    source = os.environ if source_env is None else source_env
    explicit = source.get("DEVELOPER_DIR", "").strip()
    if explicit:
        return explicit
    try:
        proc = subprocess.run(
            ["xcode-select", "-p"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode == 0:
        detected = proc.stdout.strip()
        if detected:
            return detected
    return None


def detect_extra_path_dirs(source_env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return extra PATH directories needed so `uv` is reachable under launchd."""
    if shutil.which("uv", path=":".join(CURATED_PATH_DIRS)):
        return ()
    source = os.environ if source_env is None else source_env
    candidates: list[str] = []
    uv_bin = shutil.which("uv", path=source.get("PATH", ""))
    if uv_bin:
        candidates.append(str(Path(uv_bin).resolve().parent))
    else:
        local_uv = Path.home() / ".local" / "bin" / "uv"
        if local_uv.exists() and os.access(str(local_uv), os.X_OK):
            candidates.append(str(local_uv.parent.resolve()))
    return tuple(d for d in candidates if d and d not in CURATED_PATH_DIRS)


def build_scrubbed_env(
    cache_dir: Path,
    *,
    source_env: Mapping[str, str] | None = None,
    user: str | None = None,
    extra_path_dirs: Sequence[str] | None = None,
    developer_dir: str | None = None,
) -> dict[str, str]:
    """Construct a strict allowlisted environment for the runner process.

    Nothing from `source_env` is inherited wholesale: only `DEVELOPER_DIR`
    (if `developer_dir` is not passed explicitly) and the parent directory of
    `uv` (if `extra_path_dirs` is not passed explicitly and `uv` lives outside
    `CURATED_PATH_DIRS`) are consulted. All credentials, SSH sockets, tokens,
    and operator home/config variables are stripped.
    """
    source = os.environ if source_env is None else source_env
    resolved_cache = cache_dir.expanduser().resolve()
    sandbox_home = resolved_cache / "sandbox-home"

    path_dirs: list[str] = list(CURATED_PATH_DIRS)
    if extra_path_dirs is not None:
        for entry in extra_path_dirs:
            cleaned = entry.strip()
            if cleaned and cleaned not in path_dirs:
                path_dirs.append(cleaned)
    else:
        uv_bin = shutil.which("uv", path=source.get("PATH", ""))
        if uv_bin:
            uv_dir = str(Path(uv_bin).resolve().parent)
            if uv_dir and uv_dir not in path_dirs:
                path_dirs.append(uv_dir)

    username = _resolve_user(user)
    toolcache_dir = resolved_cache / "work" / "_tool"
    env: dict[str, str] = {
        "HOME": str(sandbox_home),
        "TMPDIR": str(resolved_cache / "tmp"),
        "XDG_CONFIG_HOME": str(sandbox_home / ".config"),
        "XDG_CACHE_HOME": str(resolved_cache / "xdg-cache"),
        "UV_CACHE_DIR": str(resolved_cache / "uv-cache"),
        "UV_PYTHON_INSTALL_DIR": str(resolved_cache / "uv-python"),
        "RUNNER_TOOL_CACHE": str(toolcache_dir),
        "AGENT_TOOLSDIRECTORY": str(toolcache_dir),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "SHELL": "/bin/zsh",
        "USER": username,
        "LOGNAME": username,
        "PATH": ":".join(path_dirs),
    }

    dev_dir = (developer_dir or source.get("DEVELOPER_DIR") or "").strip()
    if dev_dir:
        env["DEVELOPER_DIR"] = dev_dir

    return env


_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def seed_python_toolcache(
    cache_dir: Path,
    *,
    minor: str = "3.11",
    scrubbed_env: Mapping[str, str] | None = None,
    machine: str | None = None,
) -> Path | None:
    """Seed `<cache_dir>/work/_tool/Python/<X.Y.Z>/<arch>` for `actions/setup-python`.

    GitHub's `actions/python-versions` macOS tarballs run a `setup.sh` that hardcodes
    `/Users/runner/hostedtoolcache`, which fails with `Permission denied` on a
    self-hosted macOS runner. Pre-populating `_tool/Python/<X.Y.Z>/<arch>` (plus the
    sibling `<arch>.complete` marker) from `uv`'s standalone relocatable CPython
    build lets `actions/setup-python` hit the local tool cache without downloading.
    """
    tool_arch = toolcache_arch(machine)
    python_tool_root = cache_dir.expanduser().resolve() / "work" / "_tool" / "Python"
    if python_tool_root.is_dir():
        for ver_dir in sorted(python_tool_root.glob(f"{minor}.*"), reverse=True):
            candidate = ver_dir / tool_arch
            marker = ver_dir / f"{tool_arch}.complete"
            if (candidate / "bin" / "python").exists() and marker.exists():
                return candidate

    env_map = dict(scrubbed_env) if scrubbed_env is not None else None
    uv_bin = shutil.which("uv", path=(env_map or {}).get("PATH")) or shutil.which("uv")
    if not uv_bin:
        return None

    install_proc = subprocess.run(
        [uv_bin, "python", "install", minor],
        env=env_map,
        capture_output=True,
        text=True,
        check=False,
    )
    if install_proc.returncode != 0:
        return None

    find_proc = subprocess.run(
        [uv_bin, "python", "find", "--no-project", "--managed-python", minor],
        env=env_map,
        capture_output=True,
        text=True,
        check=False,
    )
    raw_py = (find_proc.stdout or "").strip()
    if find_proc.returncode != 0 or not raw_py:
        return None

    py_exe = Path(raw_py).expanduser().resolve()
    if not py_exe.is_file():
        return None
    py_root = py_exe.parent.parent

    ver_proc = subprocess.run(
        [str(py_exe), "-c", "import platform; print(platform.python_version())"],
        env=env_map,
        capture_output=True,
        text=True,
        check=False,
    )
    full_ver = (ver_proc.stdout or "").strip()
    if ver_proc.returncode != 0 or not _SEMVER_RE.match(full_ver):
        return None

    dest = python_tool_root / full_ver / tool_arch
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(py_root, dest, symlinks=True, dirs_exist_ok=True)

    py_link = dest / "bin" / "python"
    if not py_link.exists():
        target = f"python{minor}" if (dest / "bin" / f"python{minor}").exists() else py_exe.name
        py_link.symlink_to(target)

    pip_check = subprocess.run(
        [str(py_link), "-m", "pip", "--version"],
        env=env_map,
        capture_output=True,
        text=True,
        check=False,
    )
    if pip_check.returncode != 0:
        subprocess.run(
            [str(py_link), "-m", "ensurepip", "--upgrade"],
            env=env_map,
            capture_output=True,
            text=True,
            check=False,
        )

    (dest.parent / f"{tool_arch}.complete").write_text("", encoding="utf-8")
    return dest


def build_launchd_plist(
    install_dir: Path,
    cache_dir: Path,
    *,
    label: str = LAUNCHD_LABEL,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Build the LaunchAgent plist dictionary pointing at `<install-dir>/mac_runner_ctl.py`."""
    resolved_install = install_dir.expanduser().resolve()
    resolved_cache = cache_dir.expanduser().resolve()
    ctl_script = resolved_install / "mac_runner_ctl.py"
    py_bin = python_executable if python_executable else stable_python_executable()
    log_dir = resolved_cache / "logs"

    return {
        "Label": label,
        "ProgramArguments": [
            py_bin,
            str(ctl_script),
            "run-wrapped",
            "--install-dir",
            str(resolved_install),
            "--cache-dir",
            str(resolved_cache),
        ],
        "WorkingDirectory": str(resolved_install),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(log_dir / "runner.stdout.log"),
        "StandardErrorPath": str(log_dir / "runner.stderr.log"),
    }


def write_launchd_plist(plist_path: Path, plist_data: Mapping[str, Any]) -> Path:
    """Write a LaunchAgent XML plist with `0600` permissions."""
    resolved = plist_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = plistlib.dumps(dict(plist_data), fmt=plistlib.FMT_XML)
    resolved.write_bytes(payload)
    os.chmod(resolved, 0o600)
    return resolved


def copy_ctl_script(install_dir: Path, source: Path | None = None) -> Path:
    """Copy this control script into `<install-dir>/mac_runner_ctl.py`."""
    src = (Path(__file__) if source is None else source).resolve()
    dst = (install_dir.expanduser().resolve() / "mac_runner_ctl.py")
    if src != dst:
        shutil.copy2(src, dst)
    os.chmod(dst, 0o700)
    return dst


def parse_release_asset(release: Mapping[str, Any], arch: str) -> tuple[str, str | None]:
    """Extract download URL and optional SHA256 for `actions-runner-<arch>-*.tar.gz`."""
    prefix = f"actions-runner-{arch}-"
    assets = release.get("assets") or []
    download_url: str | None = None
    for asset in assets:
        name = str(asset.get("name", ""))
        if name.startswith(prefix) and name.endswith(".tar.gz"):
            url = str(asset.get("browser_download_url", "")).strip()
            if url:
                download_url = url
                break
    if not download_url:
        raise RuntimeError(f"No {prefix}*.tar.gz asset found in actions/runner latest release")

    body = str(release.get("body") or "")
    sha_match = re.search(
        rf"<!--\s*BEGIN SHA {re.escape(arch)}\s*-->\s*([0-9a-fA-F]{{64}})\s*<!--\s*END SHA {re.escape(arch)}\s*-->",
        body,
    )
    expected_sha = sha_match.group(1).lower() if sha_match else None
    return (download_url, expected_sha)


def verify_sha256(path: Path, expected_hex: str) -> None:
    """Verify file SHA256 digest matches `expected_hex`."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    actual = hasher.hexdigest().lower()
    if actual != expected_hex.lower():
        raise RuntimeError(
            f"SHA256 mismatch for {path.name}: expected {expected_hex.lower()}, got {actual}"
        )


def _run_checked(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    redact_indices: Sequence[int] = (),
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        display = [
            "<redacted>" if idx in redact_indices else part
            for idx, part in enumerate(cmd)
        ]
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}): {' '.join(display)}"
            + (f"\n{detail}" if detail else "")
        )
    return proc


def set_repo_variable(repo: str, name: str, value: str) -> None:
    """Set a GitHub Actions repository variable via `gh variable set`."""
    _run_checked(["gh", "variable", "set", name, "--repo", repo, "--body", value])


def fetch_runner_token(repo: str, kind: str) -> str:
    """Obtain a short-lived `registration-token` or `remove-token` via `gh api`."""
    if kind not in ("registration-token", "remove-token"):
        raise ValueError(f"Unsupported token kind: {kind!r}")
    proc = _run_checked(
        ["gh", "api", "-X", "POST", f"repos/{repo}/actions/runners/{kind}", "--jq", ".token"]
    )
    token = proc.stdout.strip()
    if not token:
        raise RuntimeError(f"GitHub returned an empty {kind} for {repo}")
    return token


def download_and_extract_runner(install_dir: Path, cache_dir: Path, arch: str) -> None:
    """Download the latest `actions/runner` macOS tarball, verify SHA256, and extract."""
    proc = _run_checked(["gh", "api", "repos/actions/runner/releases/latest"])
    release = json.loads(proc.stdout)
    url, expected_sha = parse_release_asset(release, arch)

    tarball = cache_dir / "runner.tar.gz"
    _run_checked(["curl", "-fsSL", "-o", str(tarball), url])
    try:
        if expected_sha is not None:
            verify_sha256(tarball, expected_sha)
        _run_checked(["tar", "-xzf", str(tarball), "-C", str(install_dir)])
    finally:
        if tarball.exists():
            tarball.unlink()


def launchd_domain(uid: int | None = None) -> str:
    return f"gui/{os.getuid() if uid is None else uid}"


def launchctl_bootout(plist_path: Path, *, uid: int | None = None, label: str = LAUNCHD_LABEL) -> None:
    """Unload the LaunchAgent if loaded; ignore errors when not loaded."""
    domain = launchd_domain(uid)
    target = str(plist_path) if plist_path.exists() else f"{domain}/{label}"
    subprocess.run(
        ["launchctl", "bootout", domain, target] if plist_path.exists() else ["launchctl", "bootout", target],
        capture_output=True,
        text=True,
        check=False,
    )


def launchctl_bootstrap(plist_path: Path, *, uid: int | None = None) -> None:
    """Load the LaunchAgent into the current user's GUI launchd domain."""
    domain = launchd_domain(uid)
    _run_checked(["launchctl", "bootstrap", domain, str(plist_path)])


def launchctl_is_loaded(*, uid: int | None = None, label: str = LAUNCHD_LABEL) -> bool:
    domain = launchd_domain(uid)
    proc = subprocess.run(
        ["launchctl", "print", f"{domain}/{label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def cmd_install(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    if args.cap < 0:
        raise ValueError(f"--cap must be >= 0, got {args.cap}")

    install_dir = Path(args.install_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    plist_path = Path(args.plist).expanduser().resolve()
    runner_name = args.runner_name or default_runner_name()

    _mkdir_0700(install_dir)
    sandbox_dirs = ensure_sandbox_dirs(cache_dir)

    asset_arch, label_arch = runner_arch()
    config_sh = install_dir / "config.sh"
    if not config_sh.exists():
        download_and_extract_runner(install_dir, cache_dir, asset_arch)

    token = fetch_runner_token(repo, "registration-token")
    scrubbed_env = build_scrubbed_env(
        cache_dir,
        extra_path_dirs=detect_extra_path_dirs(),
        developer_dir=detect_developer_dir(),
    )
    seed_python_toolcache(cache_dir, scrubbed_env=scrubbed_env)

    labels = f"self-hosted,macOS,{label_arch},{RUNNER_LABEL}"
    config_cmd = [
        str(config_sh),
        "--url",
        f"https://github.com/{repo}",
        "--token",
        token,
        "--name",
        runner_name,
        "--labels",
        labels,
        "--work",
        str(sandbox_dirs["work"]),
        "--unattended",
        "--replace",
    ]
    _run_checked(config_cmd, cwd=install_dir, env=scrubbed_env, redact_indices=(4,))

    installed_ctl = copy_ctl_script(install_dir)
    plist_data = build_launchd_plist(install_dir, cache_dir)
    write_launchd_plist(plist_path, plist_data)

    launchctl_bootout(plist_path)
    launchctl_bootstrap(plist_path)

    set_repo_variable(repo, VAR_CAP, str(args.cap))
    set_repo_variable(repo, VAR_ONLINE, "1")

    print(f"Installed and started runner {runner_name!r} for {repo}")
    print(f"  install_dir: {install_dir}")
    print(f"  ctl_script:  {installed_ctl}")
    print(f"  cache_dir:   {cache_dir}")
    print(f"  plist:       {plist_path}")
    print(f"  variables:   {VAR_CAP}={args.cap}, {VAR_ONLINE}=1")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    plist_path = Path(args.plist).expanduser().resolve()

    if not plist_path.exists():
        raise RuntimeError(f"LaunchAgent plist not found at {plist_path}; run 'install' first")

    ensure_sandbox_dirs(cache_dir)
    scrubbed_env = build_scrubbed_env(
        cache_dir,
        extra_path_dirs=detect_extra_path_dirs(),
        developer_dir=detect_developer_dir(),
    )
    seed_python_toolcache(cache_dir, scrubbed_env=scrubbed_env)
    if launchctl_is_loaded():
        _run_checked(["launchctl", "kickstart", f"{launchd_domain()}/{LAUNCHD_LABEL}"])
    else:
        launchctl_bootstrap(plist_path)

    set_repo_variable(repo, VAR_ONLINE, "1")
    print(f"Started runner LaunchAgent and set {VAR_ONLINE}=1 on {repo}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    plist_path = Path(args.plist).expanduser().resolve()

    set_repo_variable(repo, VAR_ONLINE, "0")
    launchctl_bootout(plist_path)
    print(f"Set {VAR_ONLINE}=0 on {repo} and stopped runner LaunchAgent")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    install_dir = Path(args.install_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    plist_path = Path(args.plist).expanduser().resolve()

    set_repo_variable(repo, VAR_ONLINE, "0")
    launchctl_bootout(plist_path)

    config_sh = install_dir / "config.sh"
    if config_sh.exists():
        token = fetch_runner_token(repo, "remove-token")
        scrubbed_env = build_scrubbed_env(
            cache_dir,
            extra_path_dirs=detect_extra_path_dirs(),
            developer_dir=detect_developer_dir(),
        )
        _run_checked(
            [str(config_sh), "remove", "--token", token],
            cwd=install_dir,
            env=scrubbed_env,
            redact_indices=(3,),
        )

    if plist_path.exists():
        plist_path.unlink()

    print(f"Uninstalled runner for {repo} (set {VAR_ONLINE}=0, removed registration and plist)")
    return 0


def _read_local_runner_name(install_dir: Path) -> str | None:
    runner_meta = install_dir / ".runner"
    if not runner_meta.exists():
        return None
    try:
        data = json.loads(runner_meta.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    name = data.get("agentName")
    return str(name) if name else None


def cmd_status(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    plist_path = Path(args.plist).expanduser().resolve()

    status: dict[str, Any] = {
        "install_dir": str(install_dir),
        "installed": (install_dir / "config.sh").exists(),
        "runner_name": _read_local_runner_name(install_dir),
        "cache_dir": str(cache_dir),
        "plist_path": str(plist_path),
        "plist_exists": plist_path.exists(),
        "launchd_loaded": launchctl_is_loaded(),
    }

    if args.repo:
        repo = validate_repo(args.repo)
        vars_proc = _run_checked(["gh", "variable", "list", "--repo", repo, "--json", "name,value"])
        raw_vars = json.loads(vars_proc.stdout)
        var_map = {item["name"]: item["value"] for item in raw_vars}
        runners_proc = _run_checked(["gh", "api", f"repos/{repo}/actions/runners"])
        raw_runners = json.loads(runners_proc.stdout).get("runners", [])
        mac_runners = [
            {
                "name": r.get("name"),
                "os": r.get("os"),
                "status": r.get("status"),
                "busy": r.get("busy"),
                "labels": [lbl.get("name") for lbl in r.get("labels", [])],
            }
            for r in raw_runners
            if any(lbl.get("name") == RUNNER_LABEL for lbl in r.get("labels", []))
        ]
        status["repo"] = repo
        status["variables"] = {
            VAR_ONLINE: var_map.get(VAR_ONLINE),
            VAR_CAP: var_map.get(VAR_CAP),
        }
        status["github_runners"] = mac_runners

    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(f"Install dir:    {status['install_dir']} (installed={status['installed']})")
        print(f"Runner name:    {status['runner_name'] or '<unregistered>'}")
        print(f"LaunchAgent:    {status['plist_path']} (exists={status['plist_exists']}, loaded={status['launchd_loaded']})")
        if "repo" in status:
            print(f"Repo:           {status['repo']}")
            print(f"Variables:      {VAR_ONLINE}={status['variables'][VAR_ONLINE]}, {VAR_CAP}={status['variables'][VAR_CAP]}")
            if status["github_runners"]:
                for runner in status["github_runners"]:
                    print(
                        f"GitHub runner:  {runner['name']} status={runner['status']} "
                        f"busy={runner['busy']} labels={','.join(runner['labels'])}"
                    )
            else:
                print("GitHub runner:  <none registered with mac-looper label>")
    return 0


def cmd_run_wrapped(args: argparse.Namespace) -> int:
    install_dir = Path(args.install_dir).expanduser().resolve()
    cache_dir = Path(args.cache_dir).expanduser().resolve()
    run_sh = install_dir / "run.sh"
    if not run_sh.exists():
        raise RuntimeError(f"Runner entrypoint not found: {run_sh}")

    ensure_sandbox_dirs(cache_dir)
    env = build_scrubbed_env(
        cache_dir,
        extra_path_dirs=detect_extra_path_dirs(),
        developer_dir=detect_developer_dir(),
    )
    seed_python_toolcache(cache_dir, scrubbed_env=env)
    os.chdir(install_dir)
    os.execve("/bin/bash", ["/bin/bash", str(run_sh)], env)
    return 0  # pragma: no cover


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mac_runner_ctl.py",
        description="Install, start, stop, inspect, and wrap an isolated macOS GitHub Actions runner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_install = sub.add_parser("install", help="Download, register, install LaunchAgent, and enable routing.")
    p_install.add_argument("--repo", required=True, help="GitHub repository in <owner>/<repo> form.")
    p_install.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_install.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    p_install.add_argument("--plist", default=str(DEFAULT_PLIST_PATH))
    p_install.add_argument("--runner-name", default=None)
    p_install.add_argument("--cap", type=int, default=1, help="Value for MAC_RUNNER_CAP (default: 1).")
    p_install.set_defaults(func=cmd_install)

    p_start = sub.add_parser("start", help="Load/start LaunchAgent and set MAC_RUNNER_ONLINE=1.")
    p_start.add_argument("--repo", required=True)
    p_start.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    p_start.add_argument("--plist", default=str(DEFAULT_PLIST_PATH))
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="Set MAC_RUNNER_ONLINE=0 and unload LaunchAgent.")
    p_stop.add_argument("--repo", required=True)
    p_stop.add_argument("--plist", default=str(DEFAULT_PLIST_PATH))
    p_stop.set_defaults(func=cmd_stop)

    p_status = sub.add_parser("status", help="Show local LaunchAgent and optional GitHub runner status.")
    p_status.add_argument("--repo", default=None)
    p_status.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_status.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    p_status.add_argument("--plist", default=str(DEFAULT_PLIST_PATH))
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_status)

    p_wrapped = sub.add_parser("run-wrapped", help="Internal LaunchAgent entrypoint wrapping run.sh.")
    p_wrapped.add_argument("--install-dir", required=True)
    p_wrapped.add_argument("--cache-dir", required=True)
    p_wrapped.set_defaults(func=cmd_run_wrapped)

    p_uninstall = sub.add_parser("uninstall", help="Disable routing, unload LaunchAgent, deregister, delete plist.")
    p_uninstall.add_argument("--repo", required=True)
    p_uninstall.add_argument("--install-dir", default=str(DEFAULT_INSTALL_DIR))
    p_uninstall.add_argument("--cache-dir", default=str(DEFAULT_CACHE_DIR))
    p_uninstall.add_argument("--plist", default=str(DEFAULT_PLIST_PATH))
    p_uninstall.set_defaults(func=cmd_uninstall)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
