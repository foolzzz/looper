#!/usr/bin/env python3
"""Install the pinned agent CLIs for the Looper container image.

``--bundled`` runs at image build and installs the CLIs marked ``"bundled": true``
(Codex, DSH, and Grok) under ``--prefix`` (the image root). ``--on-start`` runs
from the container entrypoint and installs Claude Code and agy into the
persistent volume. Those two are never written into an image layer.

A disabled, offline, or failed first-start download is logged and does not
fail the process: Looper still starts. A checksum mismatch refuses that one
tool. The next start downloads again until the recorded version is installed.
A later start reuses an installed binary and does not download it again.

Test-only overrides (not operator configuration; do not document them as
settings). Unit tests and CI set these so they never contact the official
Claude Code or agy hosts:

- ``LOOPER_AGENT_CLI_DOWNLOAD_BASE`` rewrites each fetch to that base plus
  the official URL's path and query. Logs still name the official URL.
- ``LOOPER_AGENT_CLI_STATE`` overrides the volume state-file path.
- ``LOOPER_AGENT_CLI_VOLUME`` overrides the install volume root.
- ``LOOPER_AGENT_CLI_MANIFEST`` overrides the default manifest path.
- ``LOOPER_AGENT_CLI_ARCH`` selects the manifest architecture when ``--arch``
  is omitted. The image build passes ``--arch`` from ``TARGETARCH``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

LICENSE_SENTENCE = (
    "Claude Code and agy are not included in this image. On first start, the "
    "container downloads them from their official sources into a persistent volume; "
    "each tool is subject to its own license terms, which the operator running the "
    "container accepts. Set LOOPER_INSTALL_CLAUDE_CODE=0 or LOOPER_INSTALL_AGY=0 "
    "to skip either download."
)
CHECKSUM_RECORDED = "none published; recorded on install"
DEFAULT_VOLUME = Path("/var/lib/looper-agent-clis")
DEFAULT_MANIFEST = Path("/usr/share/looper/agent-clis.json")
_USER_AGENT = "looper-container-agent-cli/1"


class InstallError(Exception):
    """A download, checksum, or layout failure for one CLI."""


def _log(message: str) -> None:
    print(f"agent-clis: {message}", file=sys.stderr)


def _load_manifest(path: Path) -> dict:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or not isinstance(document.get("clis"), list):
        raise InstallError(f"manifest {path} has no clis list")
    return document


def _normalize_arch(explicit: str | None) -> str:
    machine = (explicit or platform.machine()).lower()
    if machine in {"x86_64", "amd64"}:
        return "amd64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    raise InstallError(f"unsupported architecture {machine}")


def _source(entry: dict, arch: str) -> dict:
    sources = entry.get("sources")
    if not isinstance(sources, dict) or arch not in sources:
        raise InstallError(f"{entry.get('name')} has no {arch} source")
    source = sources[arch]
    if not isinstance(source, dict) or not isinstance(source.get("url"), str):
        raise InstallError(f"{entry.get('name')} {arch} source is missing a url")
    return source


def _hex_sha256(value: object) -> str | None:
    if isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
        return value
    return None


def _official_sha256(source: dict) -> str | None:
    return _hex_sha256(source.get("sha256"))


def _recorded_sha256(entry: dict, source: dict) -> str | None:
    return _hex_sha256(source.get("recorded_sha256")) or _hex_sha256(entry.get("recorded_sha256"))


def _checksum_ok(actual: str, expected: str) -> bool:
    return actual == expected  # pinned digest


def _fetch_url(official: str) -> str:
    """Official URL, or the test base plus that URL's path. Logs keep the official URL."""
    base = os.environ.get("LOOPER_AGENT_CLI_DOWNLOAD_BASE", "").strip()
    if not base:
        return official
    parsed = urlsplit(official)
    query = f"?{parsed.query}" if parsed.query else ""
    return base.rstrip("/") + (parsed.path or "/") + query


def _download(url: str, dest: Path) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        response = urllib.request.urlopen(request, timeout=600)
    except urllib.error.HTTPError as exc:
        raise InstallError(f"download failed: HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise InstallError(f"download failed: {exc.reason}") from None
    hasher = hashlib.sha256()
    try:
        with response, dest.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                output.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if not dest.is_file() or dest.stat().st_size == 0:
        dest.unlink(missing_ok=True)
        raise InstallError("download failed: empty body")
    return hasher.hexdigest()


def _integrity_ok(path: Path, integrity: str) -> bool:
    algorithm, separator, expected = integrity.partition("-")
    if algorithm != "sha512" or not separator or not expected:
        return False
    hasher = hashlib.sha512()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    actual = base64.b64encode(hasher.digest()).decode("ascii")
    return actual.rstrip("=") == expected.rstrip("=")


def _verify_download(entry: dict, source: dict, blob: Path, digest: str) -> str:
    """Return ``official`` or the recorded-checksum label. Raise on mismatch."""
    official = _official_sha256(source)
    expected = official or _recorded_sha256(entry, source)
    if expected is not None and not _checksum_ok(digest, expected):
        raise InstallError("checksum mismatch")
    integrity = entry.get("integrity")
    if isinstance(integrity, str) and integrity and not _integrity_ok(blob, integrity):
        raise InstallError("checksum mismatch")
    return "official" if official else CHECKSUM_RECORDED


def _tar_name_is_safe(name: str) -> bool:
    """Reject absolute paths and ``..`` members. Python 3.11 tarfile has no data filter."""
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    return ".." not in PurePosixPath(name).parts  # tar member


def _link_is_safe(member: tarfile.TarInfo) -> bool:
    link = member.linkname
    if not link or link.startswith("/") or link.startswith("\\"):
        return False
    return ".." not in PurePosixPath(link).parts


def _check_tar_members(archive: tarfile.TarFile) -> None:
    for member in archive.getmembers():
        if not _tar_name_is_safe(member.name):
            raise InstallError(f"unsafe tar member {member.name}")
        if (member.issym() or member.islnk()) and not _link_is_safe(member):
            raise InstallError(f"unsafe tar link {member.name} -> {member.linkname}")


def _move_file(src: Path, dest: Path, mode: int = 0o755) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os_replace = os.replace
        os_replace(src, dest)
    except OSError:
        shutil.copyfile(src, dest)
        src.unlink(missing_ok=True)
    dest.chmod(mode)


def _install_file(blob: Path, dest: Path) -> None:
    _move_file(blob, dest)


def _install_tar_member(blob: Path, member_name: str, dest: Path) -> None:
    with tarfile.open(blob, "r:gz") as archive:
        _check_tar_members(archive)
        match = None
        for member in archive.getmembers():
            if member.isfile() and PurePosixPath(member.name).name == member_name:
                match = member
                break
        if match is None:
            raise InstallError(f"tar member {member_name} not found")
        extracted = archive.extractfile(match)
        if extracted is None:
            raise InstallError(f"tar member {member_name} is empty")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as output:
            shutil.copyfileobj(extracted, output)
    dest.chmod(0o755)
    blob.unlink(missing_ok=True)


def _chmod_file(path: Path) -> None:
    if path.is_file() and not path.is_symlink():
        path.chmod(path.stat().st_mode | 0o755)


def _install_tar_tree(blob: Path, dest: Path, entry: dict) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(blob, "r:gz") as archive:
        _check_tar_members(archive)
        archive.extractall(dest)
    blob.unlink(missing_ok=True)
    for relative in entry.get("require") or []:
        path = dest / relative
        if not path.is_file():
            raise InstallError(f"{entry['name']} archive is missing {relative}")
        _chmod_file(path)
    for relative in entry.get("chmod_if_present") or []:
        _chmod_file(dest / relative)


def _symlink(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.symlink_to(target)


def _run_npm(tarball: Path, prefix: Path) -> None:
    # npm treats a path with no archive suffix as a directory and looks for package.json inside it.
    package = tarball.with_suffix(".tgz")
    tarball.replace(package)
    cache = prefix.parent / ".npm-cache-looper"
    if cache.exists():
        shutil.rmtree(cache)
    env = os.environ.copy()
    env["npm_config_cache"] = str(cache)
    env["npm_config_update_notifier"] = "false"
    try:
        subprocess.run(
            [
                "npm", "install", "-g", "--prefix", str(prefix),
                "--no-audit", "--no-fund", "--omit=dev", str(package),
            ],
            check=True,
            env=env,
        )
    finally:
        shutil.rmtree(cache, ignore_errors=True)
        package.unlink(missing_ok=True)


def _copy_dsh_license(prefix: Path, image_root: Path) -> None:
    package = prefix / "lib" / "node_modules" / "@deepseek-ai" / "dsh"
    license_file = package / "LICENSE"
    if not license_file.is_file():
        found = [path for path in prefix.rglob("LICENSE") if path.is_file()]
        if not found:
            raise InstallError("dsh package LICENSE was not found after npm install")
        license_file = found[0]
    dest = image_root / "usr" / "share" / "licenses" / "dsh" / "LICENSE"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(license_file, dest)


def _copy_licence_dir(licenses: Path | None, entry: dict, image_root: Path) -> None:
    licence_dir = entry.get("licence_dir")
    if not licence_dir:
        return
    if licenses is None:
        raise InstallError(f"{entry['name']} licence files were not provided")
    source = licenses / str(licence_dir)
    if not source.is_dir():
        raise InstallError(f"{entry['name']} licence directory {source.name} is missing")
    dest = image_root / "usr" / "share" / "licenses" / str(licence_dir)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(source, dest)


def _copy_node_license(image_root: Path) -> None:
    source = Path("/usr/local/LICENSE")
    dest = image_root / "usr" / "share" / "licenses" / "node" / "LICENSE"
    if source.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        return
    if os.environ.get("LOOPER_REQUIRE_NODE_LICENSE") == "1":
        raise InstallError("Node.js LICENSE is missing at /usr/local/LICENSE")


def _manual_command(entry: dict, official_url: str, volume: Path) -> str:
    bindir = volume / "bin"
    binary = entry.get("binary") or entry["name"]
    dest = bindir / str(binary)
    if entry.get("install") == "tar-member":
        member = str(entry.get("member") or binary)
        archive = Path("/tmp/looper-agent-cli.tar.gz")
        return (
            f"curl -fsSL -o {archive} '{official_url}'"
            f" && tar -xzf {archive} -C {bindir} {member}"
            f" && mv {bindir / member} {dest}"
            f" && chmod 755 {dest}"
        )
    return f"curl -fsSL -o {dest} '{official_url}' && chmod 755 {dest}"


def _disabled(entry: dict) -> bool:
    env_name = entry.get("env")
    if not isinstance(env_name, str) or not env_name:
        return False
    return os.environ.get(env_name, "1").strip() == "0"


def _reuse_installed(record: dict | None, version: str, official_url: str, binary: Path) -> bool:
    """True when this start can keep the volume binary and skip the download."""
    if not isinstance(record, dict) or record.get("status") != "installed":
        return False
    if record.get("version") != version or record.get("official_url") != official_url:
        return False
    return binary.is_file() and binary.stat().st_size > 0  # reuse


def _state_path(volume: Path) -> Path:
    override = os.environ.get("LOOPER_AGENT_CLI_STATE", "").strip()
    return Path(override) if override else volume / "state.json"


def _load_state(path: Path) -> dict:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"tools": {}}
    if not isinstance(document, dict):
        return {"tools": {}}
    if not isinstance(document.get("tools"), dict):
        document["tools"] = {}
    return document


def _write_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _tool_record(
    version: str,
    status: str,
    official_url: str,
    digest: str,
    checksum_label: str,
    reason: str,
    command: str,
    binary: Path,
) -> dict:
    return {
        "binary": str(binary),
        "checksum": checksum_label,
        "manual_command": command,
        "official_url": official_url,
        "reason": reason,
        "sha256": digest,
        "status": status,
        "version": version,
    }


def _ensure_agy_link(name: str, binary: Path) -> None:
    if name != "agy" or not binary.is_file():
        return
    link = Path.home() / ".local" / "bin" / "agy"
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            return
        link.symlink_to(binary)
    except OSError as exc:
        _log(f"agy path link was not created: {exc}")


def _place_unbundled(entry: dict, blob: Path, binary: Path) -> None:
    kind = entry.get("install")
    if kind == "file":
        _install_file(blob, binary)
        return
    if kind == "tar-member":
        _install_tar_member(blob, str(entry.get("member") or binary.name), binary)
        return
    raise InstallError(f"{entry['name']} install kind {kind} is not used on first start")


def _on_start_one(entry: dict, arch: str, volume: Path, state: dict) -> None:
    name = str(entry["name"])
    version = str(entry["version"])
    source = _source(entry, arch)
    official = source["url"]
    binary = volume / "bin" / str(entry.get("binary") or name)
    command = _manual_command(entry, official, volume)
    tools = state["tools"]
    current = tools.get(name) if isinstance(tools.get(name), dict) else None
    if _reuse_installed(current, version, official, binary):
        _log(f"reusing {name} {version} from {binary}")
        _ensure_agy_link(name, binary)
        return
    if _disabled(entry):
        reason = f"{entry['env']}=0"
        _log(f"skipping {name}: {reason}")
        _log(f"install manually: {command}")
        tools[name] = _tool_record(version, "disabled", official, "", "", reason, command, binary)
        return
    partial = binary.with_name(f".{binary.name}.partial")
    try:
        _log(f"downloading {name} {version} from {official}")
        partial.parent.mkdir(parents=True, exist_ok=True)
        digest = _download(_fetch_url(official), partial)
        label = _verify_download(entry, source, partial, digest)
        _log(f"sha256 {digest} ({label})")
        _place_unbundled(entry, partial, binary)
        tools[name] = _tool_record(version, "installed", official, digest, label, "", command, binary)
        _ensure_agy_link(name, binary)
        _log(f"installed {name} {version}")
    except Exception as exc:
        text = str(exc).strip() or exc.__class__.__name__
        reason = text if text.startswith("download failed") or text == "checksum mismatch" else f"install failed: {text}"
        _log(f"{name}: {reason}")
        _log(f"install manually: {command}")
        tools[name] = _tool_record(version, "failed", official, "", "", reason, command, binary)
    finally:
        partial.unlink(missing_ok=True)


def _volume_root(manifest: dict, explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    override = os.environ.get("LOOPER_AGENT_CLI_VOLUME", "").strip()
    if override:
        return Path(override)
    configured = manifest.get("volume")
    if isinstance(configured, str) and configured.startswith("/"):
        return Path(configured)
    return DEFAULT_VOLUME


def install_on_start(manifest_path: Path, arch: str, volume: Path) -> None:
    manifest = _load_manifest(manifest_path)
    (volume / "bin").mkdir(parents=True, exist_ok=True)
    state_file = _state_path(volume)
    state = _load_state(state_file)
    for entry in manifest["clis"]:
        if entry.get("bundled"):
            continue
        _on_start_one(entry, arch, volume, state)
        _write_state(state_file, state)


def _bundled_one(entry: dict, arch: str, prefix: Path, licenses: Path | None) -> None:
    name = str(entry["name"])
    source = _source(entry, arch)
    official = source["url"]
    kind = entry.get("install")
    _log(f"downloading {name} {entry['version']} from {official}")
    with tempfile.TemporaryDirectory(prefix="looper-agent-cli-") as temporary:
        blob = Path(temporary) / "download"
        digest = _download(_fetch_url(official), blob)
        label = _verify_download(entry, source, blob, digest)
        _log(f"sha256 {digest} ({label})")
        if kind == "file":
            _install_file(blob, prefix / "usr" / "local" / "bin" / str(entry.get("binary") or name))
        elif kind == "tar-tree":
            dest = prefix / str(entry.get("dest") or f"/opt/{name}").lstrip("/")
            _install_tar_tree(blob, dest, entry)
            link_target = entry.get("link_target")
            if isinstance(link_target, str) and link_target:
                _symlink(prefix / "usr" / "local" / "bin" / str(entry.get("binary") or name), link_target)
        elif kind == "npm":
            npm_prefix = prefix / str(entry.get("prefix") or "/opt/looper-dsh").lstrip("/")
            if npm_prefix.exists():
                shutil.rmtree(npm_prefix)
            npm_prefix.mkdir(parents=True)
            _run_npm(blob, npm_prefix)
            _copy_dsh_license(npm_prefix, prefix)
            link_target = entry.get("link_target")
            if isinstance(link_target, str) and link_target:
                _symlink(prefix / "usr" / "local" / "bin" / str(entry.get("binary") or name), link_target)
        else:
            raise InstallError(f"{name} install kind {kind} cannot be bundled")
    _copy_licence_dir(licenses, entry, prefix)
    _log(f"installed {name} {entry['version']}")


def install_bundled(manifest_path: Path, arch: str, prefix: Path, licenses: Path | None) -> None:
    manifest = _load_manifest(manifest_path)
    for entry in manifest["clis"]:
        if not entry.get("bundled"):
            _log(f"not bundled, left for first start: {entry.get('name')}")
            continue
        _bundled_one(entry, arch, prefix, licenses)
    _copy_node_license(prefix)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    manifest_override = os.environ.get("LOOPER_AGENT_CLI_MANIFEST", "").strip()
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path(manifest_override) if manifest_override else DEFAULT_MANIFEST,
    )
    parser.add_argument("--arch", default=None)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bundled", action="store_true")
    mode.add_argument("--on-start", action="store_true")
    parser.add_argument("--prefix", type=Path, default=Path("/"))
    parser.add_argument("--volume", type=Path, default=None)
    parser.add_argument("--licenses", type=Path, default=None)
    args = parser.parse_args(argv)
    arch_env = os.environ.get("LOOPER_AGENT_CLI_ARCH", "").strip()
    arch = _normalize_arch(args.arch or arch_env or None)
    if args.on_start:
        print(LICENSE_SENTENCE, file=sys.stderr)
        try:
            manifest = _load_manifest(args.manifest)
            install_on_start(args.manifest, arch, _volume_root(manifest, args.volume))
        except Exception as exc:
            _log(f"installer failed: {exc}; starting Looper anyway")
        return 0
    try:
        install_bundled(args.manifest, arch, args.prefix, args.licenses)
    except Exception as exc:
        raise SystemExit(str(exc)) from None
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
