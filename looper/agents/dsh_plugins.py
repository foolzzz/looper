"""Local DSH plugins registered by copy into a Looper-managed, content-addressed, immutable store.

The operator points at a local plugin directory. Looper copies it (refusing symlinks and package-manager config files),
installs its dependencies offline without running any script, and fingerprints the installed PLUGIN TREE: the copied
plugin, its ``node_modules``, the lockfile and the install manifest. The tree is all the store holds: no DSH home, no
profile file, no ``cordis*.yml``. The fingerprint is computed over exactly the bytes that are moved into the store, and
``verify_registered`` re-hashes that same walk and returns the tree path.

Order of events, so that no plugin code runs before the operator agreed: ``stage`` (copy, install, check, fingerprint:
no plugin code runs) -> the operator confirms the file list and fingerprint -> ``commit`` (re-check the fingerprint, smoke
launch on a scratch COPY inside a throwaway DSH home, re-check again, move the pre-smoke tree into the store). Anything
the smoke launch wrote is discarded with the scratch copy. The sealed store stays read-only: a launch composes a fresh,
per-launch writable DSH home that references the stored plugin read-only (``place_tree``), after ``verify_registered``.
The module is synchronous and does blocking IO: callers run it in a thread.

Dependencies are offline by construction. A direct dependency is a tarball whose real path is inside the plugin's own
source directory (so it is copied, listed with its hash and read from the copy); every transitive dependency is read from
the tarballs' own manifests and must be such a tarball too (a tarball with more than one top-level ``package.json`` is
refused: which one the package manager would read is ambiguous), and the lockfile and every ``package.json`` of the
installed tree are checked again after the install. The plugin's own ``package.json`` is read from the copy, and a file
is copied without following links (a link that appears after the listing is refused). A registry spec cannot be satisfied offline: a direct one is refused, a
transitive one makes the install fail. Packages in the engine's own scope are refused as dependencies (shadowing).

Boundaries stated honestly: every agent on the machine is the same OS user and bash is no OS sandbox, so "the source is
not writable by agents" is only a path check plus the operator seeing the file list and hashes. That guards against
accidental edits and indirect injection, not against an attacker running as the same user. Plugin code runs in the DSH
process as the operator and is not bound by DSH's sandbox. The smoke launch has no sandbox either: a refused
registration may already have run the plugin's code, and that code may have left processes behind that are no longer in
the process group the launch killed. Its environment is built from nothing (private HOME and DSH home, no operator
token, no database URL, a loopback fake model endpoint).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

DIRNAME = "dsh-plugins"
PROFILE = "looper-plugin"  # the one shared DSH profile a stored plugin version lives in
PLUGIN_DIR = "plugin"  # the copied source, inside the plugin tree
TREE_DIR = "tree"  # the plugin tree, inside a staging directory
LAUNCH_ENTRIES = (PLUGIN_DIR, "node_modules")  # what a launch's DSH profile needs from the stored tree
SUPPORTED_DSH = "0.3.0-rc.4"

SANDBOX_WARNING = "插件工具不受 DSH 沙箱约束，在进程内以操作者身份执行。"
KEY_WARNING = "在准入网关上线之前，插件还能读到这个 Profile 的模型 API key。"
BOUNDARY_NOTE = ("路径检查和这份文件清单只能防误改和间接注入，防不住以同一操作系统用户运行的攻击者。")

# What a copy never takes along, and what makes it refuse.
SKIPPED_DIRS = frozenset({"node_modules", ".git"})
REFUSED_FILES = frozenset({".npmrc", ".pnpmfile.cjs", ".pnpmfile.mjs", "pnpm-workspace.yaml"})
MAX_FILES = 2000
MAX_BYTES = 50 * 1024 * 1024
RESERVED_SCOPES = ("@deepseek-ai/", "@looper/")  # built-in and Looper-shipped plugins: never a user plugin's name
NAME_PATTERN = re.compile(r"^(@[a-z0-9][a-z0-9._-]{0,63}/)?[a-z0-9][a-z0-9._-]{0,99}$")
FINGERPRINT_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_SCRIPTS = ("preinstall", "install", "postinstall", "prepare", "prepublish", "prepack", "postpack")
_DEPENDENCY_FIELDS = ("dependencies", "optionalDependencies", "peerDependencies")
_SENSITIVE_KEY = re.compile(r"(key|token|secret|pass|pwd|jwt|private|credential|auth|cookie|bearer|session)", re.IGNORECASE)
_COUNT_KEY = re.compile(r"(max|min|limit|count|total|size|num|ttl|timeout|length|budget|ratio|threshold)", re.IGNORECASE)
_URL_QUERY_SECRET = re.compile(r"([?&;#][^=&#;\s]*(?:key|token|secret|pass|pwd|jwt|credential|auth|sig|cookie|session)"
                               r"[^=&#;\s]*=)[^&#;\s]*", re.IGNORECASE)
# A bare credential under a key that says nothing: a JWT, a well-known token prefix, a long token-like blob, or a
# whitespace-free value that names what it is.
_BARE_SECRET = re.compile(
    r"^(?:eyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?|(?:sk|pk|rk|ghp|gho|ghs|xox[a-z])[-_][\w-]{8,}|AKIA[0-9A-Z]{12,}"
    r"|(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9+/=_-]{32,}|[^\s/:]*(?:token|secret|passw|bearer)[^\s/:]*)$",
    re.IGNORECASE)
_URL_CREDENTIALS = re.compile(r"(?<=://)[^/\s@]+@")
_AUTH_VALUE = re.compile(r"^\s*(bearer|basic|token)\s+\S", re.IGNORECASE)
_REGISTRY_SPEC = re.compile(r"^[0-9A-Za-z.^~<>=*| +-]*$")  # a version range or a dist-tag: needs the registry
_PATH_KEY = re.compile(r"(path|dir|file|root|cwd)s?$", re.IGNORECASE)
PNPM_TIMEOUT = 180
SMOKE_TIMEOUT = 60


class PluginError(Exception):
    """A refusal with a stable ``code`` (what the operator can act on) and a message naming the cause."""

    def __init__(self, code: str, message: str, *, details: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.details = tuple(details)


# --- engine seam ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SmokeResult:
    tools: tuple[str, ...] = ()  # the tools the launch offered the model
    config_keys: tuple[str, ...] = ()  # the keys of the plugin's exported config schema
    stdout_junk: tuple[str, ...] = ()  # lines the process wrote to stdout that are not protocol frames
    error: str | None = None  # the launch did not reach a working session
    tool_digests: tuple[tuple[str, str], ...] = ()  # (name, sha256 of the whole tool definition), one per tool offered


class Engine(Protocol):
    """What registration needs from DSH: tests substitute a stand-in, ``DshEngine`` drives the installed one."""

    def version(self) -> str: ...

    def init_profile(self, dsh_home: Path, profile: str) -> Path:
        """Create ``profile`` (a copy of the shipped sdk profile) under ``dsh_home``; return its directory."""

    def smoke(self, dsh_home: Path, profile: str, package: str | None, work: Path) -> SmokeResult:
        """Launch the profile once, with ``package`` inserted when given, and report what it registered."""


Runner = Callable[[Sequence[str], Mapping[str, str], Path, int], "subprocess.CompletedProcess[str]"]


def run_process(argv: Sequence[str], env: Mapping[str, str], cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), env=dict(env), cwd=str(cwd), capture_output=True, text=True, timeout=timeout,
                          check=False, stdin=subprocess.DEVNULL)


def _tool_path() -> str:
    """PATH of a registration subprocess: the directories of the node and pnpm in use, then the system's."""
    found = [str(Path(shutil.which(name) or "").resolve().parent) for name in ("node", "pnpm") if shutil.which(name)]
    return os.pathsep.join([*dict.fromkeys(found), "/usr/bin", "/bin"])


def clean_environment(home: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """A subprocess environment built from nothing: no inherited ``npm_config_*``, token, proxy or ``NODE_*``; the
    operator's ``~/.npmrc`` is never read because HOME is a private empty directory."""
    home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": _tool_path(), "HOME": str(home), "LANG": "en_US.UTF-8", "TMPDIR": str(home / "tmp"),
        "XDG_CONFIG_HOME": str(home / "xdg-config"), "XDG_DATA_HOME": str(home / "xdg-data"),
        "XDG_CACHE_HOME": str(home / "xdg-cache"), "XDG_STATE_HOME": str(home / "xdg-state"),
        "npm_config_userconfig": str(home / "empty-user.npmrc"), "npm_config_globalconfig": str(home / "empty-global.npmrc"),
        "npm_config_cache": str(home / "npm-cache"), "npm_config_offline": "true", "npm_config_ignore_scripts": "true",
        "npm_config_registry": "http://127.0.0.1:9/", "npm_config_update_notifier": "false",
    }
    (home / "tmp").mkdir(exist_ok=True)
    env.update(extra or {})
    return env


def pnpm_install(tree: Path, home: Path, *, runner: Runner = run_process) -> None:
    """Install the plugin tree's dependencies from what is on disk. Offline, no lifecycle scripts, no ``.pnpmfile``, a
    store inside the throwaway home, a flat ``node_modules`` and copies rather than links, so the installed tree holds
    its own files."""
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise PluginError("pnpm_unavailable", "pnpm is not installed, so a plugin's dependencies cannot be installed")
    argv = [pnpm, "install", "--offline", "--ignore-scripts", "--ignore-pnpmfile", "--frozen-lockfile=false",
            "--store-dir", str(home / "pnpm-store"), "--config.package-import-method=copy",
            "--config.node-linker=hoisted", "--config.auto-install-peers=false",
            "--config.manage-package-manager-versions=false", "--reporter=append-only"]
    try:
        done = runner(argv, clean_environment(home, {"PNPM_HOME": str(home / "pnpm-home")}), tree, PNPM_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise PluginError("install_failed", f"the offline install took longer than {PNPM_TIMEOUT} s") from None
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip().splitlines()[-3:]
        raise PluginError("install_failed", "the offline install failed: " + " | ".join(tail), details=tail)


# --- path checks ---------------------------------------------------------------------------------------------------


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def check_location(path: Path, runtime_root: Path, work_dirs: Iterable[str | Path], *, what: str) -> Path:
    """The resolved ``path`` when it is absolute, not under (or containing) the runtime root and not under, equal to or
    containing any work directory; else a refusal. The same check for a plugin source and for a path-type plugin setting."""
    if not path.is_absolute():
        raise PluginError("path_not_absolute", f"{what} must be an absolute path")
    resolved = path.resolve()
    root = runtime_root.resolve()
    if _inside(resolved, root) or _inside(root, resolved):
        raise PluginError("path_in_runtime_root", f"{what} must not be inside Looper's runtime directory (or contain it)")
    for entry in work_dirs:
        if not str(entry).strip():
            continue
        candidate = Path(str(entry))
        if not candidate.is_absolute():
            continue
        directory = candidate.resolve()
        if _inside(resolved, directory):
            raise PluginError("path_in_work_dir", f"{what} must not be inside a work directory ({directory})")
        if _inside(directory, resolved):
            raise PluginError("path_in_work_dir", f"{what} must not contain a work directory ({directory})")
    return resolved


# --- semver ranges (the subset DSH plugins use; anything else is refused) ------------------------------------------

_VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def _parse_version(text: str) -> tuple[tuple[int, int, int], tuple[Any, ...]]:
    match = _VERSION.match(text.strip())
    if match is None:
        raise ValueError(text)
    pre = tuple((0, int(part), "") if part.isdigit() else (1, 0, part)
                for part in match.group(4).split(".")) if match.group(4) else ()
    return (int(match.group(1)), int(match.group(2)), int(match.group(3))), pre


def _compare(left: str, right: str) -> int:
    (lv, lp), (rv, rp) = _parse_version(left), _parse_version(right)
    if lv != rv:
        return -1 if lv < rv else 1
    if lp == rp:
        return 0
    if not lp:
        return 1
    if not rp:
        return -1
    return -1 if lp < rp else 1


def satisfies(version: str, spec: str) -> bool:
    """Whether ``version`` is in the npm range ``spec`` (exact, comparators, ``^``, ``~``, ``*``, ``||``). A range
    outside that subset raises ``ValueError``: a plugin that cannot be matched is refused, never assumed compatible."""
    release, pre = _parse_version(version)
    for alternative in spec.split("||"):
        tokens = alternative.replace(">= ", ">=").replace("<= ", "<=").replace("> ", ">").replace("< ", "<").split()
        wildcard = not tokens or (len(tokens) == 1 and tokens[0] in ("*", "x"))
        # npm: a prerelease version is only in a range that names a prerelease of the same major.minor.patch.
        if pre and (wildcard or not any(_names_prerelease(token, release) for token in tokens)):
            continue
        if wildcard or all(_token_matches(version, token) for token in tokens):
            return True
    return False


def _names_prerelease(token: str, release: tuple[int, int, int]) -> bool:
    number, pre = _parse_version(token.lstrip("<>=^~"))  # a malformed token raises: the range is not understood
    return bool(pre) and number == release


def _token_matches(version: str, token: str) -> bool:
    for operator in (">=", "<=", ">", "<", "="):
        if token.startswith(operator):
            order = _compare(version, token[len(operator):])
            return {">=": order >= 0, "<=": order <= 0, ">": order > 0, "<": order < 0, "=": order == 0}[operator]
    if token[:1] in "^~":
        (major, minor, patch), _ = _parse_version(token[1:])
        floor = token[1:]
        if token[0] == "~":
            ceiling = f"{major}.{minor + 1}.0"
        elif major:
            ceiling = f"{major + 1}.0.0"
        elif minor:
            ceiling = f"0.{minor + 1}.0"
        else:
            ceiling = f"0.0.{patch + 1}"
        return _compare(version, floor) >= 0 and _compare(version, ceiling) < 0
    return _compare(version, token) == 0


# --- fingerprints --------------------------------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def tree_fingerprint(root: Path) -> str:
    """sha256 over every entry of the installed tree: its path, its kind, and its content (a file's bytes and executable
    bit, a symlink's target). A symlink must stay inside the tree once EVERY hop is resolved (a chain of links that each
    point inside can still lead out); any other kind of entry is refused. The tree holds the plugin, its
    ``node_modules``, the lockfile and the install manifest: one changed byte changes it. It is the one walk the store
    keeps: what is hashed is exactly what is moved into the store and what ``verify_registered`` hashes again."""
    base = root.resolve()
    digest = hashlib.sha256()
    entries: list[str] = []
    for current, dirs, files in os.walk(base, followlinks=False):
        here = Path(current)
        for name in (*dirs, *files):
            entries.append(str((here / name).relative_to(base)))
    for relative in sorted(entries):
        path = base / relative
        info = path.lstat()
        mode = info.st_mode
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            if not _inside(Path(os.path.realpath(path)), base):
                raise PluginError("symlink_escapes", f"{relative} is a symlink leading out of the plugin tree")
            record = f"l\0{relative}\0{target}\0"
        elif stat.S_ISDIR(mode):
            record = f"d\0{relative}\0"
        elif stat.S_ISREG(mode):
            record = f"f\0{relative}\0{'x' if mode & 0o111 else '-'}\0{_sha256_file(path)}\0"
        else:
            raise PluginError("special_file", f"{relative} is neither a file, a directory nor a symlink")
        digest.update(record.encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


def config_fingerprint(config: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode()).hexdigest()


def config_digest(config: Mapping[str, Any]) -> str:
    """The hash of a plugin config that is shown, exported and recorded: of the config with every secret masked
    (``mask_config``), so the hash never depends on a secret and a low-entropy one cannot be guessed from it offline.
    A changed secret therefore leaves it unchanged; any other change to the config changes it."""
    return config_fingerprint(mask_config(config))


def launch_fingerprint(tree: str, config: Mapping[str, Any]) -> str:
    """What a launch pins: the installed tree and the config it is started with, secrets masked (``config_digest``)."""
    return hashlib.sha256(f"{tree}\0{config_digest(config)}".encode()).hexdigest()


# --- copy ----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CopiedFile:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Manifest:
    name: str
    version: str
    engines_dsh: str
    files: tuple[CopiedFile, ...]
    skipped: tuple[str, ...]  # directories the copy leaves out
    scripts: tuple[str, ...]  # lifecycle scripts the package declares: they are NOT run
    dependencies: tuple[str, ...]


def _refuse_all(code: str, message: str, items: list[str]) -> PluginError:
    return PluginError(code, f"{message}: {', '.join(items[:10])}{' …' if len(items) > 10 else ''}", details=items)


def _read_package(source: Path) -> dict[str, Any]:
    try:
        data = json.loads((source / "package.json").read_text())
    except (OSError, ValueError):
        raise PluginError("bad_package", "the directory has no readable package.json") from None
    if not isinstance(data, dict):
        raise PluginError("bad_package", "package.json must be an object")
    return data


def _reserved(name: str) -> bool:
    """A package name in the engine's own scope (or Looper's), also when written as an ``npm:`` alias target."""
    target = name[4:].rsplit("@", 1)[0] if name.startswith("npm:") else name
    return any(target.startswith(scope) for scope in RESERVED_SCOPES)


def _vendored_tarball(spec: Any, source: Path) -> str:
    """The path, relative to ``source``, of the tarball a ``file:`` spec names. It must be an absolute path whose REAL
    path is a regular file inside the plugin's own source directory (so it is copied with the plugin, listed with its
    hash and read from the copy), outside the directories the copy leaves out; else a refusal."""
    if not (isinstance(spec, str) and spec.startswith("file:") and Path(spec[5:]).is_absolute()
            and spec.endswith((".tgz", ".tar.gz"))):
        raise PluginError("dependency_not_offline", "not an absolute file: path to a tarball")
    real = Path(os.path.realpath(spec[5:]))
    if not _inside(real, source) or real == source:
        raise PluginError("dependency_not_offline", "the tarball is not inside the plugin's own directory")
    relative = real.relative_to(source)
    if not real.is_file() or SKIPPED_DIRS.intersection(relative.parts):
        raise PluginError("dependency_not_offline", "the tarball is not a file the plugin copy takes along")
    return relative.as_posix()


def _check_package(data: Mapping[str, Any], dsh_version: str, source: Path) -> tuple[
        str, str, str, tuple[str, ...], tuple[str, ...], dict[str, str]]:
    name, version = data.get("name"), data.get("version")
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise PluginError("bad_package", "package.json needs a lowercase package name")
    if any(name.startswith(scope) for scope in RESERVED_SCOPES):
        raise PluginError("reserved_name", f"{name} is in a namespace of built-in or Looper-shipped plugins")
    if not isinstance(version, str):
        raise PluginError("bad_package", "package.json needs a version")
    try:
        _parse_version(version)
    except ValueError:
        raise PluginError("bad_package", f"{version!r} is not a semantic version") from None
    engines = data.get("engines")
    wanted = engines.get("dsh") if isinstance(engines, dict) else None
    if not isinstance(wanted, str):
        raise PluginError("bad_package", "package.json must declare engines.dsh")
    try:
        compatible = satisfies(dsh_version, wanted)
    except ValueError:
        raise PluginError("engine_mismatch", f"engines.dsh {wanted!r} is not a range Looper can match") from None
    if not compatible:
        raise PluginError("engine_mismatch", f"插件要求 DSH {wanted}，当前 {dsh_version}")
    bad: list[str] = []
    reserved: list[str] = []
    dependencies: list[str] = []
    direct: dict[str, str] = {}
    for kind in _DEPENDENCY_FIELDS:
        entries = data.get(kind) or {}
        if not isinstance(entries, dict):
            raise PluginError("bad_package", f"{kind} must be an object")
        for dependency, spec in entries.items():
            dependencies.append(f"{dependency}@{spec}")
            if _reserved(dependency) or _reserved(str(spec)):
                reserved.append(f"{dependency}@{spec}")
                continue
            try:
                direct[dependency] = _vendored_tarball(spec, source)
            except PluginError:
                bad.append(f"{dependency}@{spec}")
    if reserved:
        raise _refuse_all("reserved_name", "dependencies in a namespace of built-in or Looper-shipped plugins", reserved)
    if bad:
        raise _refuse_all("dependency_not_offline", "dependencies must be absolute file: paths to tarballs inside the "
                          "plugin directory (vendored); nothing is fetched", bad)
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    return (name, version, wanted, tuple(sorted(dependencies)), tuple(s for s in _SCRIPTS if s in scripts), direct)


_TARBALL_MANIFEST_BYTES = 1 << 20
_MAX_TARBALLS = 200


def _tarball_manifest(path: Path) -> dict[str, Any]:
    """The ``package.json`` at the top of an npm tarball, read without extracting anything. A tarball with more than one
    top-level ``package.json`` (another top-level directory, or the same member twice) is ambiguous: the package manager
    may use a different one than Looper reads, so it is refused rather than guessed."""
    found: dict[str, Any] | None = None
    try:
        with tarfile.open(path, "r:*") as archive:
            seen = 0
            for member in archive:
                parts = Path(member.name).parts
                if len(parts) == 2 and parts[1] == "package.json" and ".." not in parts:
                    seen += 1
                    if seen > 1:
                        raise PluginError("dependency_not_offline",
                                          f"{path.name} has more than one top-level package.json, so which one the "
                                          "package manager uses is ambiguous")
                    if not member.isfile() or member.size > _TARBALL_MANIFEST_BYTES:
                        break
                    handle = archive.extractfile(member)
                    data = json.loads(handle.read()) if handle is not None else None
                    if not isinstance(data, dict):
                        break
                    found = data
    except (OSError, tarfile.TarError, ValueError):
        found = None
    if found is None:
        raise PluginError("dependency_not_offline", f"{path.name} is not a readable npm tarball")
    return found


def vendored_closure(source: Path, plugin_copy: Path, direct: Mapping[str, str]) -> dict[str, str]:
    """``{package name: path of its tarball inside the copy}`` for the direct dependencies and every transitive one,
    read from the COPY's tarballs before anything is installed. A transitive dependency must be a tarball inside the
    plugin's own source directory as well (the same rule as a direct one); a registry spec cannot be satisfied offline
    and is left to fail the install; any other kind of spec (path, link, git, URL, workspace) is refused."""
    found: dict[str, str] = {}
    queue = list(direct.items())
    bad: list[str] = []
    while queue:
        name, relative = queue.pop()
        if found.get(name, relative) != relative:
            raise PluginError("dependency_conflict", f"{name} is vendored as two different tarballs")
        if name in found:
            continue
        found[name] = relative
        if len(found) > _MAX_TARBALLS:
            raise PluginError("too_large", f"the plugin vendors more than {_MAX_TARBALLS} tarballs")
        manifest = _tarball_manifest(plugin_copy / relative)
        for kind in ("dependencies", "optionalDependencies"):
            entries = manifest.get(kind) or {}
            if not isinstance(entries, dict):
                bad.append(f"{relative}: {kind} is not an object")
                continue
            for dependency, spec in entries.items():
                label = f"{relative}: {dependency}@{spec}"
                if _reserved(dependency) or _reserved(str(spec)):
                    raise PluginError("reserved_name", f"{label} is in a namespace of built-in or Looper-shipped plugins")
                if isinstance(spec, str) and (spec.startswith("npm:") or _REGISTRY_SPEC.match(spec)):
                    continue
                try:
                    queue.append((dependency, _vendored_tarball(spec, source)))
                except PluginError:
                    bad.append(label)
    if bad:
        raise _refuse_all("dependency_not_offline", "a vendored tarball depends on something that is not a tarball "
                          "inside the plugin directory", bad)
    return found


_LOCKFILE_REFERENCE = re.compile(r"(?<![\w-])(?:file|link|workspace|portal|git\+\w+|git|github|https?|ssh):[^\s,}'\"]*")
_LOCKFILE_RESOLUTION = re.compile(r"^\s+resolution:\s*\{(.*)\}\s*$")
_ALLOWED_REFERENCE = re.compile(rf"^file:(?:\./)?{PLUGIN_DIR}(?:/[^\s]*)?$")


def check_installed_tree(tree: Path, source: Path) -> None:
    """After the install: every resolution in the lockfile is the copied plugin or a tarball inside the copy (nothing
    from a registry, a path, a link, git or a URL), and every ``package.json`` in the installed tree declares only
    dependencies that are version ranges or vendored tarballs inside the plugin's source directory, none of them in
    the engine's scope. Covers the transitive dependencies. Raises ``PluginError``."""
    bad: list[str] = []
    lock = tree / "pnpm-lock.yaml"
    if lock.is_file():
        for line in lock.read_text(errors="replace").splitlines():
            resolution = _LOCKFILE_RESOLUTION.match(line)
            if resolution and not (f"directory: {PLUGIN_DIR}," in resolution.group(1) + ","
                                   or re.search(rf"tarball: file:{PLUGIN_DIR}/", resolution.group(1))):
                bad.append(line.strip()[:120])
            for reference in _LOCKFILE_REFERENCE.findall(line):
                if not _ALLOWED_REFERENCE.match(reference) or ".." in reference:
                    bad.append(reference[:120])
    for current, dirs, files in os.walk(tree, followlinks=False):
        here = Path(current)
        if "package.json" not in files or here == tree:  # the tree's own install manifest is Looper's, not the plugin's
            continue
        relative = str(here.relative_to(tree))
        try:
            data = json.loads((here / "package.json").read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("name"), str) and _reserved(data["name"]):
            bad.append(f"{relative}: package {data['name']} is in a reserved namespace")
        for kind in ("dependencies", "optionalDependencies"):
            entries = data.get(kind)
            for dependency, spec in (entries.items() if isinstance(entries, dict) else ()):
                if _reserved(dependency) or _reserved(str(spec)):
                    bad.append(f"{relative}: {dependency}@{spec}")
                elif not (isinstance(spec, str) and (spec.startswith("npm:") or _REGISTRY_SPEC.match(spec))):
                    try:
                        _vendored_tarball(spec, source)
                    except PluginError:
                        bad.append(f"{relative}: {dependency}@{spec}")
    if bad:
        raise _refuse_all("dependency_not_offline", "the installed tree refers to something outside the plugin directory",
                          bad)


def copy_source(source: Path, destination: Path) -> tuple[tuple[CopiedFile, ...], tuple[str, ...]]:
    """Copy ``source`` into ``destination`` (a new directory) by the copy rules. Refuses, naming every offender: a
    symlink, a file that configures the package manager, a special file, a source that is too large. ``node_modules`` and
    ``.git`` are not copied. Returns the copied files and the skipped directories."""
    symlinks: list[str] = []
    forbidden: list[str] = []
    special: list[str] = []
    skipped: list[str] = []
    copied: list[tuple[Path, str]] = []
    total = 0
    for current, dirs, files in os.walk(source, followlinks=False):
        here = Path(current)
        keep = []
        for name in sorted(dirs):
            path = here / name
            relative = str(path.relative_to(source))
            if path.is_symlink():
                symlinks.append(relative)
            elif name in SKIPPED_DIRS:
                skipped.append(relative)
            else:
                keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = here / name
            relative = str(path.relative_to(source))
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                symlinks.append(relative)
            elif name in REFUSED_FILES:
                forbidden.append(relative)
            elif not stat.S_ISREG(info.st_mode):
                special.append(relative)
            else:
                total += info.st_size
                copied.append((path, relative))
    if symlinks:
        raise _refuse_all("symlink", "the plugin directory contains symbolic links", symlinks)
    if forbidden:
        raise _refuse_all("forbidden_file", "the plugin directory contains package-manager configuration", forbidden)
    if special:
        raise _refuse_all("special_file", "the plugin directory contains files that are not regular", special)
    if len(copied) > MAX_FILES or total > MAX_BYTES:
        raise PluginError("too_large", f"the plugin directory exceeds {MAX_FILES} files or {MAX_BYTES // (1 << 20)} MB")
    files_out = []
    for path, relative in copied:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        executable = _copy_nofollow(source, relative, target)
        target.chmod(0o755 if executable else 0o644)
        files_out.append(CopiedFile(relative, target.stat().st_size, _sha256_file(target)))
    return tuple(files_out), tuple(skipped)


def _copy_nofollow(source: Path, relative: str, target: Path) -> bool:
    """Copy one listed file without following a link at any component of its path: each directory is opened relative to
    the one before it, and a link that took the place of an entry after the listing is refused. Returns whether the file
    is executable (read from the open file, not from the path)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    parts = Path(relative).parts
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(source, os.O_RDONLY | os.O_DIRECTORY))
        for part in parts[:-1]:
            descriptors.append(os.open(part, flags | os.O_DIRECTORY, dir_fd=descriptors[-1]))
        descriptor = os.open(parts[-1], flags | getattr(os, "O_NONBLOCK", 0), dir_fd=descriptors[-1])
        descriptors.append(descriptor)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise PluginError("special_file", f"{relative} is no longer a regular file")
        with os.fdopen(os.dup(descriptor), "rb") as handle, target.open("wb") as out:
            shutil.copyfileobj(handle, out)
        return bool(info.st_mode & 0o111)
    except OSError as error:
        raise PluginError("symlink", f"{relative} changed while it was copied (a link or a missing entry): "
                          f"{error.strerror or error}") from None
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


# --- staging and committing ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Staged:
    """A plugin copied and installed under a staging directory, not yet run and not yet registered."""

    directory: Path  # the staging directory; only ``tree`` inside it is ever moved into the store
    manifest: Manifest
    fingerprint: str  # of ``tree``

    @property
    def tree(self) -> Path:
        return self.directory / TREE_DIR


def store_root(runtime_root: Path) -> Path:
    return runtime_root / DIRNAME


def _version_dir(runtime_root: Path, fingerprint: str) -> Path:
    return store_root(runtime_root) / "store" / fingerprint


def stage(source: Path, *, runtime_root: Path, work_dirs: Iterable[str | Path], engine: Engine,
          runner: Runner = run_process) -> Staged:
    """Check ``source``, copy it, install its dependencies offline, check what was installed and fingerprint the plugin
    tree. No plugin code runs. Raises ``PluginError``; a partial staging directory is removed."""
    resolved = check_location(source, runtime_root, work_dirs, what="the plugin directory")
    if source.is_symlink() or not resolved.is_dir():
        raise PluginError("source_missing", "the plugin directory does not exist or is a symbolic link")
    dsh_version = engine.version()
    _check_package(_read_package(resolved), dsh_version, resolved)  # a cheap refusal before anything is copied
    staging = store_root(runtime_root) / "staging" / uuid.uuid4().hex
    staging.mkdir(parents=True, mode=0o700)
    try:
        tree = staging / TREE_DIR
        files, skipped = copy_source(resolved, tree / PLUGIN_DIR)
        # Everything below is decided from the COPY (what is hashed and installed), never from the source again.
        name, version, wanted, dependencies, scripts, direct = _check_package(
            _read_package(tree / PLUGIN_DIR), dsh_version, resolved)
        # The tarballs are read from the copy (what is hashed and installed), never from the source again.
        tarballs = vendored_closure(resolved, tree / PLUGIN_DIR, direct)
        overrides = {dependency: f"file:./{PLUGIN_DIR}/{relative}" for dependency, relative in sorted(tarballs.items())}
        document: dict[str, Any] = {"name": "looper-plugin-tree", "private": True,
                                    "dependencies": {name: f"file:./{PLUGIN_DIR}"}}
        if overrides:
            document["pnpm"] = {"overrides": overrides}
        (tree / "package.json").write_text(json.dumps(document, indent=2) + "\n")
        pnpm_install(tree, staging / "home", runner=runner)
        # The throwaway home (store, caches) is not part of the plugin; only the tree is.
        shutil.rmtree(staging / "home")
        check_installed_tree(tree, resolved)
        return Staged(staging, Manifest(name, version, wanted, files, skipped, scripts, dependencies),
                      tree_fingerprint(tree))
    except BaseException:
        discard(staging, runtime_root)
        raise


def discard(directory: Path, runtime_root: Path) -> None:
    """Remove a staging or store directory under the plugin store (read-only files included); anything else is ignored."""
    root = store_root(runtime_root).resolve()
    target = directory.resolve()
    if not _inside(target, root) or target == root or not target.exists():
        return
    for current, dirs, files in os.walk(target, followlinks=False):
        for name in (*dirs, *files):
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(path.stat().st_mode | 0o200)
    target.chmod(target.stat().st_mode | 0o700)
    shutil.rmtree(target)


def sweep_staging(runtime_root: Path, *, older_than: float = 3600.0, now: float | None = None) -> int:
    """Remove staging directories nobody confirmed in time; returns how many."""
    root = store_root(runtime_root) / "staging"
    if not root.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - older_than
    removed = 0
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and entry.stat().st_mtime < cutoff:
            discard(entry, runtime_root)
            removed += 1
    return removed


@dataclass(frozen=True)
class Version:
    fingerprint: str
    version: str
    tools: tuple[str, ...]
    config_keys: tuple[str, ...]
    engines_dsh: str
    files: int
    registered_at: float

    def to_dict(self) -> dict[str, Any]:
        return {"fingerprint": self.fingerprint, "version": self.version, "tools": list(self.tools),
                "config_keys": list(self.config_keys), "engines_dsh": self.engines_dsh, "files": self.files,
                "registered_at": self.registered_at}


_BASELINE: dict[str, tuple[str, ...]] = {}
_BASELINE_DIGESTS: dict[str, dict[str, str]] = {}
_registry_lock = threading.Lock()


def place_tree(tree: Path, profile_dir: Path, *, link: bool) -> None:
    """Put the plugin and its ``node_modules`` into a DSH profile directory: by copy (a smoke launch: whatever the
    launch writes stays in the copy) or by symlink (a real launch from the sealed store, which stays read-only: the
    profile directory itself is a fresh, per-launch, writable one that the engine's own files live in)."""
    for entry in LAUNCH_ENTRIES:
        source = tree / entry
        if not source.exists():
            continue
        target = profile_dir / entry
        if link:
            os.symlink(source, target)
        elif source.is_dir():
            shutil.copytree(source, target, symlinks=True)
        else:
            shutil.copyfile(source, target)


def _digests(result: SmokeResult) -> dict[str, str]:
    return dict(result.tool_digests)


def commit(staged: Staged, *, runtime_root: Path, engine: Engine, expected: str | None = None) -> Version:
    """Register a staged plugin: re-check its fingerprint (against ``expected``, what the operator confirmed, and against
    the tree itself), launch a scratch COPY once inside a throwaway DSH home, require a clean stdout, record the tools
    and config keys, and move the PRE-SMOKE tree into the store. Raises ``PluginError``; the staging directory is
    removed on any failure. Whatever the smoke launch wrote is discarded with its scratch copy."""
    try:
        recomputed = tree_fingerprint(staged.tree)
        if recomputed != staged.fingerprint or (expected is not None and expected != recomputed):
            raise PluginError("fingerprint_mismatch", "the staged plugin changed after it was shown for confirmation")
        smoke_home = staged.directory / "smoke"
        work = smoke_home / "work"
        work.mkdir(parents=True)
        package = staged.manifest.name
        baseline_key = engine.version()
        if baseline_key not in _BASELINE:
            engine.init_profile(smoke_home / "dsh-base", PROFILE)
            base = engine.smoke(smoke_home / "dsh-base", PROFILE, None, work)
            if base.error or base.stdout_junk:
                raise PluginError("smoke_failed", f"the DSH baseline launch failed: {base.error or 'stdout not clean'}")
            _BASELINE[baseline_key] = base.tools
            _BASELINE_DIGESTS[baseline_key] = _digests(base)
        profile = engine.init_profile(smoke_home / "dsh", PROFILE)
        place_tree(staged.tree, profile, link=False)
        result = engine.smoke(smoke_home / "dsh", PROFILE, package, work)
        if result.stdout_junk:
            raise PluginError("stdout_polluted", "the plugin wrote to stdout outside the protocol: "
                              + " | ".join(line[:80] for line in result.stdout_junk[:3]), details=result.stdout_junk[:3])
        if result.error:
            raise PluginError("smoke_failed", f"the plugin did not start: {result.error}")
        base_names, base_digests, digests = _BASELINE[baseline_key], _BASELINE_DIGESTS.get(baseline_key, {}), _digests(result)
        # A plugin tool that reuses a built-in's name is not visible as "new": its definition differs from the
        # baseline's, or the name is offered twice. Recorded and refused, never silently dropped from the set.
        clashes = sorted({name for name in result.tools if name in base_names and (
            result.tools.count(name) > 1 or (name in digests and name in base_digests and digests[name] != base_digests[name]))})
        if clashes:
            raise PluginError("tool_name_collision", "the plugin registers a tool with the name of a built-in tool: "
                              + ", ".join(clashes), details=clashes)
        tools = tuple(sorted(set(result.tools) - set(base_names)))
        # ``looper_`` is Looper's own tool namespace (the platform tools plugin registers it at launch): a user
        # plugin must not offer the model a tool there, and a clash is better refused here than at launch.
        reserved = tuple(name for name in tools if name.startswith("looper_"))
        if reserved:
            raise PluginError("tool_name_reserved", "the plugin registers a tool in Looper's own looper_ namespace: "
                              + ", ".join(reserved), details=reserved)
        if tree_fingerprint(staged.tree) != recomputed:
            raise PluginError("fingerprint_mismatch", "the plugin tree changed while it was checked")
        destination = _version_dir(runtime_root, recomputed)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise PluginError("already_registered", "this exact plugin tree is already in the store")
        os.replace(staged.tree, destination)
        try:
            _seal(destination)
            if tree_fingerprint(destination) != recomputed:
                raise PluginError("fingerprint_mismatch", "the plugin tree changed while it was moved into the store")
        except BaseException:
            discard(destination, runtime_root)  # never leave a half-registered directory: the same tree can register again
            raise
        discard(staged.directory, runtime_root)  # the scratch copy, the smoke launch's files, everything but the tree
        return Version(recomputed, staged.manifest.version, tools, tuple(sorted(result.config_keys)),
                       staged.manifest.engines_dsh, len(staged.manifest.files), time.time())
    except BaseException:
        if staged.directory.exists():
            discard(staged.directory, runtime_root)
        raise


def _seal(directory: Path) -> None:
    """Drop write permission from the stored tree (it is immutable by content; this stops accidental edits)."""
    for current, dirs, files in os.walk(directory, followlinks=False):
        for name in (*files, *dirs):
            path = Path(current) / name
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)
    directory.chmod(directory.stat().st_mode & ~0o222)


# --- registry ------------------------------------------------------------------------------------------------------


class Registry:
    """The registered plugins: ``<runtime root>/dsh-plugins/registry.json`` (names, versions, the selected one) beside
    the immutable store. One writer at a time within the process; each write replaces the file atomically."""

    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = runtime_root
        self.path = store_root(runtime_root) / "registry.json"

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {"plugins": {}}
        except (OSError, ValueError):
            raise PluginError("registry_unreadable", "the plugin registry file is unreadable") from None
        if not isinstance(data, dict) or not isinstance(data.get("plugins"), dict):
            raise PluginError("registry_unreadable", "the plugin registry file is malformed")
        return data

    def _write(self, data: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, name = tempfile.mkstemp(dir=self.path.parent, prefix=".registry-")
        try:
            with os.fdopen(handle, "w") as out:
                out.write(json.dumps(data, indent=2, sort_keys=True))
            os.replace(name, self.path)
        except BaseException:
            Path(name).unlink(missing_ok=True)
            raise

    def list(self) -> list[dict[str, Any]]:
        plugins = self._read()["plugins"]
        return [{"name": name, "selected": entry.get("selected"), "versions": entry.get("versions", [])}
                for name, entry in sorted(plugins.items())]

    def get(self, name: str) -> dict[str, Any]:
        entry = self._read()["plugins"].get(name)
        if entry is None:
            raise PluginError("not_found", f"no plugin named {name!r} is registered")
        return {"name": name, "selected": entry.get("selected"), "versions": entry.get("versions", [])}

    def add(self, name: str, version: Version) -> None:
        """Register the version ``commit`` just stored. When that cannot be written, the stored directory is removed
        again, so the same tree can be registered later instead of reporting ``already_registered``."""
        try:
            with _registry_lock:
                data = self._read()
                entry = data["plugins"].setdefault(name, {"selected": None, "versions": []})
                entry["versions"].append(version.to_dict())
                entry["selected"] = version.fingerprint  # a new version is the one new bindings pick up
                self._write(data)
        except BaseException:
            discard(_version_dir(self.runtime_root, version.fingerprint), self.runtime_root)
            raise

    def select(self, name: str, fingerprint: str) -> None:
        with _registry_lock:
            data = self._read()
            entry = data["plugins"].get(name)
            if entry is None:
                raise PluginError("not_found", f"no plugin named {name!r} is registered")
            if fingerprint not in {v["fingerprint"] for v in entry["versions"]}:
                raise PluginError("not_found", f"{name} has no registered version with that fingerprint")
            entry["selected"] = fingerprint
            self._write(data)

    def remove(self, name: str, referenced_by: Sequence[str]) -> list[str]:
        """Unregister ``name`` and delete its stored versions. Refused, naming them, while Profiles reference it."""
        if referenced_by:
            raise PluginError("referenced", f"{name} is used by Profiles: {', '.join(referenced_by)}",
                              details=list(referenced_by))
        with _registry_lock:
            data = self._read()
            entry = data["plugins"].pop(name, None)
            if entry is None:
                raise PluginError("not_found", f"no plugin named {name!r} is registered")
            self._write(data)
        removed = [v["fingerprint"] for v in entry["versions"]]
        for fingerprint in removed:
            discard(_version_dir(self.runtime_root, fingerprint), self.runtime_root)
        return removed


def verify_registered(runtime_root: Path, name: str, fingerprint: str) -> Path:
    """The stored plugin TREE of ``name`` at ``fingerprint``, or ``PluginError``: the version is not registered, its
    directory is gone, or its tree no longer hashes to the fingerprint (a changed, added or removed entry, anywhere in
    the version directory). The hash is the same walk that fingerprinted the staged tree. A launch calls this first,
    does not start on any failure, and runs from a fresh writable DSH home that references the returned tree
    (``place_tree``); nothing else in the version directory is read."""
    if not FINGERPRINT_PATTERN.match(fingerprint):
        raise PluginError("fingerprint_mismatch", "not a plugin fingerprint")
    entry = Registry(runtime_root).get(name)
    if fingerprint not in {v["fingerprint"] for v in entry["versions"]}:
        raise PluginError("not_found", f"{name} has no registered version with that fingerprint")
    tree = _version_dir(runtime_root, fingerprint)
    if not tree.is_dir():
        raise PluginError("fingerprint_mismatch", f"the stored files of {name} are missing")
    if tree_fingerprint(tree) != fingerprint:
        raise PluginError("fingerprint_mismatch", f"the stored files of {name} no longer match their fingerprint")
    return tree


# --- confirmation text ---------------------------------------------------------------------------------------------


def confirmation_text(staged: Staged, *, listed: int = 200) -> str:
    manifest = staged.manifest
    lines = [f"登记本地 DSH 插件 {manifest.name}@{manifest.version}（要求 DSH {manifest.engines_dsh}）。",
             f"指纹（整棵已安装插件目录的 sha256）：{staged.fingerprint}",
             f"复制的文件（{len(manifest.files)} 个，sha256 前 12 位）："]
    lines += [f"  {item.path}  {item.size} B  {item.sha256[:12]}" for item in manifest.files[:listed]]
    if len(manifest.files) > listed:
        lines.append(f"  … 另有 {len(manifest.files) - listed} 个文件")
    if manifest.skipped:
        lines.append("未复制的目录：" + "、".join(manifest.skipped))
    if manifest.dependencies:
        lines.append("离线安装的依赖：" + "、".join(manifest.dependencies))
    if manifest.scripts:
        lines.append("包里声明了安装/构建脚本：" + "、".join(manifest.scripts) + "（这些脚本没有被执行，也不会被执行）")
    lines += [SANDBOX_WARNING, KEY_WARNING, BOUNDARY_NOTE,
              "确认后会在一份临时副本里启动一次来记录它注册的工具（被拒绝的登记也可能已经运行过插件代码）；源目录之后不会再被读取。"]
    return "\n".join(lines)


# --- optional built-in plugins -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BuiltinSpec:
    config_keys: frozenset[str]
    path_keys: frozenset[str] = frozenset()


# Each entry is reviewed on its own. Never here: the hooks bridge (its relative ``configPath`` is read against the
# process's working directory, so it would run a repository's hooks) and the MCP client (an entry point to any external
# process).
BUILTIN_ALLOWLIST: dict[str, BuiltinSpec] = {
    "@deepseek-ai/dsh-tool-str-replace-editor": BuiltinSpec(frozenset({"maxOutputChars", "description"})),
}


@dataclass(frozen=True)
class BuiltinEntry:
    package: str
    config: dict[str, Any]
    fingerprint: str  # hash of the package id and its config: a built-in has no tree of its own


def _walk_paths(value: Any, key: str, path_keys: frozenset[str], found: list[tuple[str, str]],
                declared: bool = False) -> None:
    """Collect the strings that are paths: under a declared path key at any depth, or under a key named like one."""
    declared = declared or key in path_keys
    if isinstance(value, dict):
        for inner_key, inner in value.items():
            _walk_paths(inner, str(inner_key), path_keys, found, declared)
    elif isinstance(value, list):
        for item in value:
            _walk_paths(item, key, path_keys, found, declared)
    elif isinstance(value, str) and (declared or _PATH_KEY.search(key)):
        found.append((key, value))


def check_config_paths(config: Mapping[str, Any], path_keys: Iterable[str], runtime_root: Path,
                       work_dirs: Iterable[str | Path]) -> None:
    """Every path-type setting must be an absolute path that passes the source-directory checks. A relative path is
    resolved by the DSH process against its working directory, which is where an agent can plant files."""
    found: list[tuple[str, str]] = []
    _walk_paths(dict(config), "", frozenset(path_keys), found)
    dirs = list(work_dirs)
    for key, value in found:
        if ".." in Path(value).parts:
            raise PluginError("path_not_absolute", f"setting {key} must not contain '..'")
        check_location(Path(value), runtime_root, dirs, what=f"setting {key}")


def check_builtin(package: str, config: Mapping[str, Any], *, runtime_root: Path,
                  work_dirs: Iterable[str | Path]) -> BuiltinEntry:
    """A built-in plugin an operator may enable: on the allowlist, config keys known, path-type values absolute and
    checked. The config is part of its fingerprint."""
    spec = BUILTIN_ALLOWLIST.get(package)
    if spec is None:
        raise PluginError("builtin_not_allowed", f"{package} is not an allowed built-in plugin")
    unknown = sorted(set(config) - spec.config_keys)
    if unknown:
        raise PluginError("config_invalid", f"unknown settings for {package}: {', '.join(unknown)}")
    check_config_paths(config, spec.path_keys, runtime_root, work_dirs)
    clean = json.loads(json.dumps(dict(config)))
    return BuiltinEntry(package, clean, hashlib.sha256(f"{package}\0{config_fingerprint(clean)}".encode()).hexdigest())


def mask_config(config: Mapping[str, Any], path_keys: Iterable[str] = ()) -> dict[str, Any]:
    """The config as an export may carry it: a value under a key that names a secret (key, token, secret, password, pwd, jwt,
    auth, credential, cookie, session) or that looks like an auth header value becomes ``***`` whole, a path-type value
    its sha256, and the user and password of a URL are replaced."""
    keys = frozenset(path_keys)

    def mask(key: str, value: Any, declared: bool = False) -> Any:
        declared = declared or key in keys
        if isinstance(value, (str, dict, list)) and (_SENSITIVE_KEY.search(key) or (
                isinstance(value, str) and (_AUTH_VALUE.match(value) or _BARE_SECRET.match(value)))):
            return "***"  # a secret under any key that names one, whatever its shape; a credential-looking value
        if (isinstance(value, (int, float)) and not isinstance(value, bool) and _SENSITIVE_KEY.search(key)
                and not _COUNT_KEY.search(key)):
            return "***"  # digits under a secret key (a PIN, a numeric token); counts and limits stay readable
        if isinstance(value, dict):
            return {inner_key: mask(str(inner_key), inner, declared) for inner_key, inner in value.items()}
        if isinstance(value, list):
            return [mask(key, item, declared) for item in value]
        if isinstance(value, str) and (declared or _PATH_KEY.search(key)):
            return "sha256:" + hashlib.sha256(value.encode()).hexdigest()
        if isinstance(value, str):
            return _URL_QUERY_SECRET.sub(r"\1***", _URL_CREDENTIALS.sub("***@", value))
        return value

    return {key: mask(str(key), value) for key, value in config.items()}


# --- the installed DSH ---------------------------------------------------------------------------------------------

_DISABLED = ("hmr", "settings", "config-editor", "plugin-manager", "tool-plugin-manager", "credentials", "authorization",
             "deepseek-account", "llm-deepseek-account", "llm-pi-ai", "otel", "session-log-deepseek",
             "plugin-package-inventory-deepseek", "session-title-llm", "agent-instructions", "remote-access", "typert",
             "typert-loader", "typert-gateway", "connection", "file-upload", "session-telemetry-otel",
             "web-search-deepseek", "web-deepseek-api",
             "action-cards", "creation-recommendations", "plugin-recommendations", "mcp-manager",
             "cordis-host-runner", "tool-cordis", "upstream-skills", "cli-account")
_KEY_ENV = "DEEPSEEK_API_KEY"
_PROBE_SCRIPT = """\
const [, , name] = process.argv
const out = { keys: [] }
try {
  const module = await import(name)
  const config = module.Config
  if (config && config.dict && typeof config.dict === 'object') out.keys = Object.keys(config.dict)
} catch (error) { out.error = String(error && error.message || error) }
process.stdout.write(JSON.stringify(out))
"""


def _smoke_patch(base_url: str, work: Path, package: str | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [{"id": name, "disabled": True} for name in _DISABLED]
    model = "smoke-model"
    config = {
        "agent-default-model": {"provider": "deepseek-official", "model": model},
        "llm-deepseek": {"apiKeyEnv": _KEY_ENV, "baseURL": base_url, "reasoningEffort": "high", "models": [{"id": model}]},
        "sandbox-policy": {"mode": "danger-full-access", "workspaceRoot": str(work)},
        "approval": {"policy": "never"},
        "skill-filesystem": {"includeDefaultRoots": False, "customSkillDirs": [], "watch": False},
        "tool-web": {"fetch": False, "search": False},
        "compaction-basic": {"auto": True, "thresholdRatio": 0.8, "headroomTokens": 65536, "retainRatio": 0.16,
                             "maxTokens": 65536, "compactionRetries": 1, "maxOverflowRetries": 1,
                             "summarizationProvider": "deepseek-official", "summarizationModel": model,
                             "modelPolicies": []},
    }
    rows += [{"id": key, "config": value} for key, value in config.items()]
    if package is not None:
        rows.append({"insert": [{"id": "looper-registered-plugin", "name": package}]})
    return rows


class _Endpoint:
    """A loopback Messages endpoint that records the tool names of the one request a smoke launch makes and answers 'ok'."""

    def __init__(self) -> None:
        self.tools: list[str] = []
        self.digests: dict[str, str] = {}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:
                try:
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                except ValueError:
                    body = {}
                offered = [t for t in body.get("tools", []) if isinstance(t, dict)]
                owner.tools = [str(t.get("name")) for t in offered]
                owner.digests = {str(t.get("name")): hashlib.sha256(json.dumps(t, sort_keys=True).encode()).hexdigest()
                                 for t in offered}
                events = [
                    {"type": "message_start", "message": {"id": "smoke", "type": "message", "role": "assistant",
                                                          "model": "smoke-model", "content": [],
                                                          "usage": {"input_tokens": 1, "output_tokens": 0}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                    {"type": "message_stop"}]
                wire = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.http.server_port}"

    def __enter__(self) -> _Endpoint:
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.http.shutdown()
        self.http.server_close()


class DshEngine:
    """The installed ``dsh``. Every launch has a private HOME and DSH home, a scrubbed environment and a loopback fake
    model endpoint with a synthetic key: no real key, no internet needed."""

    def __init__(self, executable: str = "dsh", *, runner: Runner = run_process) -> None:
        self.executable = executable
        self.runner = runner

    def _binary(self) -> str:
        found = shutil.which(self.executable)
        if found is None:
            raise PluginError("dsh_unavailable", "dsh is not installed")
        return found

    def version(self) -> str:
        with tempfile.TemporaryDirectory(prefix="looper-dsh-version-") as home:
            done = self.runner([self._binary(), "--version"], clean_environment(Path(home)), Path(home), 30)
        text = (done.stdout or "").strip().splitlines()
        if done.returncode != 0 or not text:
            raise PluginError("dsh_unavailable", "dsh --version failed")
        return text[-1].strip()

    def init_profile(self, dsh_home: Path, profile: str) -> Path:
        home = dsh_home.parent / "home"
        env = clean_environment(home, {"DSH_HOME": str(dsh_home), "DSH_AGENTS_HOME": str(dsh_home.parent / "agents")})
        done = self.runner([self._binary(), "--profile", profile, "--from-default-profile", "sdk", "--dump-config"],
                           env, dsh_home.parent, 60)
        directory = dsh_home / "profiles" / profile
        if done.returncode != 0 or not (directory / "package.json").is_file():
            raise PluginError("install_failed", "dsh could not create the plugin profile")
        return directory

    def smoke(self, dsh_home: Path, profile: str, package: str | None, work: Path) -> SmokeResult:
        home = dsh_home.parent / "home-smoke"
        env = clean_environment(home, {"DSH_HOME": str(dsh_home), "DSH_AGENTS_HOME": str(dsh_home.parent / "agents-smoke"),
                                       _KEY_ENV: "smoke-synthetic-key"})
        keys: tuple[str, ...] = ()
        if package is not None:
            probe = dsh_home / "profiles" / profile / "looper-config-probe.mjs"
            probe.write_text(_PROBE_SCRIPT)
            node = shutil.which("node") or "node"
            done = self.runner([node, str(probe), package], env, probe.parent, 30)
            try:
                keys = tuple(sorted(json.loads(done.stdout or "{}").get("keys", [])))
            except ValueError:
                keys = ()
            probe.unlink()
        with _Endpoint() as endpoint:
            patch = dsh_home.parent / "smoke-patch.json"
            patch.write_text(json.dumps(_smoke_patch(endpoint.url, work, package)))
            launched = _launch(self._binary(), profile, patch, env, work, SMOKE_TIMEOUT)
            launched = SmokeResult(tuple(endpoint.tools), keys, launched.stdout_junk, launched.error,
                                   tuple(sorted(endpoint.digests.items())))
        return launched


def _launch(binary: str, profile: str, patch: Path, env: Mapping[str, str], work: Path, timeout: int) -> SmokeResult:
    """Run ``dsh --profile`` once over its JSON-RPC stdio: initialize, one prompt, wait for idle, shut down."""
    import queue
    import signal

    process = subprocess.Popen([binary, "--profile", profile, "--patch", str(patch)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(env), cwd=str(work),
                               start_new_session=True)
    frames: queue.Queue[dict[str, Any]] = queue.Queue()
    junk: list[str] = []

    def read() -> None:
        assert process.stdout is not None
        for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\n")
            try:
                frame = json.loads(line)
                if not (isinstance(frame, dict) and frame.get("jsonrpc") == "2.0"):
                    raise ValueError
            except ValueError:
                junk.append(line)
                continue
            frames.put(frame)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    counter = [0]

    def send(method: str, params: dict[str, Any]) -> int:
        counter[0] += 1
        assert process.stdin is not None
        process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": counter[0], "method": method, "params": params}) + "\n").encode())
        process.stdin.flush()
        return counter[0]

    def wait(predicate: Callable[[dict[str, Any]], bool], seconds: float) -> dict[str, Any] | None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                frame = frames.get(timeout=0.2)
            except queue.Empty:
                if process.poll() is not None and frames.empty():
                    return None
                continue
            if "id" in frame and "method" in frame:  # a request from DSH to the host: refuse every one
                assert process.stdin is not None
                process.stdin.write((json.dumps({"jsonrpc": "2.0", "id": frame["id"], "error": {
                    "code": -32601, "message": "not supported"}}) + "\n").encode())
                process.stdin.flush()
            if predicate(frame):
                return frame
        return None

    error: str | None = None
    try:
        first = send("initialize", {"cwd": str(work), "provider": "deepseek-official", "model": "smoke-model"})
        reply = wait(lambda f: f.get("id") == first, timeout / 2)
        if reply is None or "error" in reply:
            error = "initialize failed" if reply is not None else "no reply to initialize (the process may have exited)"
        else:
            send("session/prompt", {"sessionId": "smoke", "contentBlocks": [{"type": "text", "text": "go"}]})
            idle = wait(lambda f: f.get("method") == "session.status" and (f.get("params") or {}).get("status") == "idle",
                        timeout / 2)
            if idle is None:
                error = "the launch did not finish its one turn"
    except (BrokenPipeError, OSError):
        error = "the process closed its input"
    finally:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        thread.join(timeout=2)
    return SmokeResult(stdout_junk=tuple(junk), error=error)
