"""Component manifests read from immutable Git objects, wheels or loaded files."""
from __future__ import annotations

import ast
import asyncio
import csv
import hashlib
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

CONFIG = Path(__file__).with_name("components.toml")
WEB_SOURCE_RECORD = ".source-fingerprint"
RUNTIME_RECORD = "looper/.runtime-fingerprint"
SEAT_SOURCES = ("looper/agents/ops/__init__.py", "looper/agents/room.py",
                "looper/agents/ops/room.py", "looper/agents/ops/vault.py")


@dataclass(frozen=True)
class Manifest:
    version: str
    loaded_at: str
    components: dict[str, str]
    adoption: dict
    verification: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping) -> Manifest:
        if not isinstance(value, Mapping) or not all(key in value for key in
                ("version", "loaded_at", "components", "adoption")):
            raise ValueError("invalid system components manifest")
        components, adoption = value["components"], value["adoption"]
        if (not isinstance(components, dict) or set(components) != {"web", "control_plane", "keeper", "runners"}
                or not all(_is_hash(v) for v in components.values())
                or not isinstance(adoption, dict)
                or set(adoption) != {"run_manifest_version", "work_contract", "review_contract", "seat_tools",
                                     "keeper_protocols"}):
            raise ValueError("invalid system components fingerprints")
        if (type(adoption["run_manifest_version"]) is not int or adoption["run_manifest_version"] < 0
                or not all(_is_hash(adoption[k]) for k in ("work_contract", "review_contract"))
                or not isinstance(adoption["seat_tools"], dict)
                or set(adoption["seat_tools"]) != {"worker", "reviewer"}
                or not all(_is_hash(v) for v in adoption["seat_tools"].values())
                or not isinstance(adoption["keeper_protocols"], list)
                or not all(isinstance(v, str) for v in adoption["keeper_protocols"])):
            raise ValueError("invalid system adoption fingerprints")
        return cls(str(value["version"]), str(value["loaded_at"]), dict(components), dict(adoption),
                   dict(value.get("verification", {})))


def _is_hash(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatchcase(path, pattern) and ("**" in pattern or path.count("/") == pattern.count("/"))
               for pattern in patterns)


def check_coverage(paths: Iterable[str], config: dict | None = None) -> None:
    config = config or tomllib.loads(CONFIG.read_text())
    unknown = [path for path in paths if not _matches(path, config["ignore"]["paths"])
               and not any((_matches(path, spec["include"]) and not _matches(path, spec.get("exclude", ())))
                           or _matches(path, spec.get("verify", ()))
                           for spec in config["components"].values())]
    if unknown:
        raise ValueError("unclassified tracked files (classify their top-level directory): " + ", ".join(sorted(unknown)))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint_digests(digests: Mapping[str, str]) -> str:
    return _sha("".join(f"{path} {digests[path]}\n" for path in sorted(digests)).encode())


def _fingerprint(files: Mapping[str, bytes]) -> str:
    return _fingerprint_digests({path: _sha(data) for path, data in files.items()})


def _recorded_hash(data: bytes) -> str:
    value = data.decode("ascii").strip()
    if not _is_hash(value):
        raise ValueError("invalid recorded component source fingerprint")
    return value


def _runtime_hash(files: Mapping[str, bytes]) -> str:
    if RUNTIME_RECORD in files:
        return _recorded_hash(files[RUNTIME_RECORD])
    project = tomllib.loads(files.get("pyproject.toml", b"").decode()).get("project", {})
    declarations = {key: project[key] for key in ("dependencies", "requires-python") if key in project}
    inputs = {"project": json.dumps(declarations, sort_keys=True, separators=(",", ":")).encode()}
    if "uv.lock" in files:
        inputs["uv.lock"] = files["uv.lock"]
    return _fingerprint(inputs)


def _runtime_files(root: Path) -> dict[str, bytes]:
    files = {"pyproject.toml": (root / "pyproject.toml").read_bytes()} if (root / "pyproject.toml").is_file() else {}
    lock = root / "uv.lock"
    if lock.is_file():
        # uv creates an untracked lock when this repository has none. Only a
        # distributed lock is a target input shared by Git and wheel installs.
        if not (root / ".git").exists() or _git(root, "ls-files", "--", "uv.lock").strip():
            files["uv.lock"] = lock.read_bytes()
    return files


def runtime_fingerprint(root: Path) -> str:
    """Build-time runtime dependency declarations, also carried inside wheels."""
    return _runtime_hash(_runtime_files(root))


def _paths(directory: Path) -> Iterable[Path]:
    for current, directories, filenames in os.walk(directory):
        directories[:] = [name for name in directories if name not in {"node_modules", "__pycache__"}]
        for name in (*directories, *filenames):
            yield Path(current) / name


def _source_paths(root: Path, *, include_web: bool = True) -> Iterable[Path]:
    if (root / ".git").exists():
        targets = ("looper", "web", "runners", "pyproject.toml", "uv.lock") if include_web else (
            "looper", "runners", "pyproject.toml", "uv.lock")
        names = _git(root, "ls-files", "-z", "--", *targets)
        return (root / name.decode() for name in names.split(b"\0") if name)
    records = list(root.glob("looper-*.dist-info/RECORD"))
    if records:
        names = set()
        for record in records:
            with record.open(newline="") as source:
                names.update(row[0] for row in csv.reader(source)
                             if row and row[0].startswith("looper/") and ".." not in Path(row[0]).parts)
        return (root / name for name in sorted(names))
    # Unpacked source trees have neither Git metadata nor installed wheel records.
    prefixes = ("looper", "web", "runners") if include_web else ("looper", "runners")
    return (path for prefix in prefixes for path in _paths(root / prefix))


def record_web_source(root: Path, dist: Path) -> str:
    """Record the source inputs actually used by a dashboard build."""
    patterns = tomllib.loads((root / "looper/components.toml").read_text())["components"]["web"]["include"]
    files = {path.relative_to(root).as_posix(): path.read_bytes()
             for path in _source_paths(root)
             if path.is_file() and _matches(path.relative_to(root).as_posix(), patterns)}
    fingerprint = _fingerprint(files)
    (dist / WEB_SOURCE_RECORD).write_text(fingerprint + "\n")
    return fingerprint


def web_fingerprints(static_dir: Path) -> tuple[str, str]:
    """Source identity for plans and asset identity for verification, from served files."""
    files = {"web/dist/" + path.relative_to(static_dir).as_posix(): path.read_bytes()
             for path in static_dir.rglob("*") if path.is_file()}
    record = files.get("web/dist/" + WEB_SOURCE_RECORD)
    # Pre-fingerprint builds are deliberately distinct from a source target, so
    # the first upgrade rebuilds them rather than incorrectly reporting NOOP.
    source = _recorded_hash(record) if record is not None else _fingerprint({})
    assets = {p: b for p, b in files.items() if not p.endswith("/" + WEB_SOURCE_RECORD)}
    return source, _fingerprint(assets)


def _literal(source: bytes, name: str):
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"target is missing constant {name}")


@lru_cache(maxsize=8)
def _seat_tools(sources: tuple[tuple[str, bytes], ...]) -> dict:
    try:
        result = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("_component_probe.py"))],
                                input=json.dumps({p: b.decode("utf-8") for p, b in sources}), text=True,
                                capture_output=True, timeout=30, check=True)
        listings = json.loads(result.stdout)
        return {role: _sha(json.dumps(listing, sort_keys=True, separators=(",", ":")).encode())
                for role, listing in listings.items()}
    except (subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("cannot read target Worker/Reviewer seat tool contracts") from exc


def _manifest(files: Mapping[str, bytes], *, packaged: bool, web_source_hash: str | None = None) -> Manifest:
    config = tomllib.loads(files.get("looper/components.toml", CONFIG.read_bytes()).decode())
    canonical = {}
    for path, data in files.items():
        alias = config.get("aliases", {}).get(path + "/")
        if alias is not None:
            expected = posixpath.relpath(alias.rstrip("/"), posixpath.dirname(path)).encode()
            if data != expected:
                raise ValueError(f"invalid component alias target: {path}")
            continue
        for prefix, destination in config.get("aliases", {}).items():
            if path.startswith(prefix):
                path = destination + path[len(prefix):]
                break
        if path in canonical and canonical[path] != data:
            raise ValueError(f"conflicting component aliases for {path}")
        canonical[path] = data
    files = canonical
    digests: dict[str, str] = {}

    def digest(path: str) -> str:
        value = digests.get(path)
        if value is None:
            value = _sha(files[path])
            digests[path] = value
        return value

    hashes = {}
    for name, spec in config["components"].items():
        if name == "web" and web_source_hash is not None:
            hashes[name] = web_source_hash
            continue
        if name == "web" and packaged:
            record = files.get("looper/web/dashboard/" + WEB_SOURCE_RECORD)
            hashes[name] = _recorded_hash(record) if record is not None else _fingerprint({})
            continue
        patterns = spec["include"]
        exclude = spec.get("exclude", ())
        selected_paths = [path for path in files if _matches(path, patterns) and not _matches(path, exclude)]
        if name == "control_plane":
            selected = {path: digest(path) for path in selected_paths if path not in ("pyproject.toml", "uv.lock")}
            selected["runtime-dependencies"] = _sha(_runtime_hash(files).encode())
        else:
            selected = {path: digest(path) for path in selected_paths}
        hashes[name] = _fingerprint_digests(selected)
    verify_patterns = config["components"]["web"]["verify"]
    built = {p.replace("looper/web/dashboard/", "web/dist/", 1): digest(p) for p in files
             if _matches(p, verify_patterns) and not p.endswith("/" + WEB_SOURCE_RECORD)}
    contracts = files["looper/agents/system_prompt.py"]
    adoption = {"run_manifest_version": config["adoption"]["run_manifest_version"],
                "work_contract": _sha(_literal(contracts, "WORK_CONTRACT").encode()),
                "review_contract": _sha(_literal(contracts, "REVIEW_CONTRACT").encode()),
                "seat_tools": _seat_tools(tuple((p, files[p]) for p in SEAT_SOURCES)),
                "keeper_protocols": sorted(set(config["adoption"]["keeper_protocols"]))}
    return Manifest(_literal(files["looper/__init__.py"], "__version__"),
                    datetime.now(timezone.utc).isoformat(), hashes, adoption, {"web": _fingerprint_digests(built)})


def _git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    # Isolated service environments may omit system tools from PATH. Keep Git
    # available for distinguishing distributed locks from locally generated ones.
    git = shutil.which("git") or shutil.which("git", path=os.defpath) or "git"
    try:
        return subprocess.run([git, "-C", str(repo), *args], input=data, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, check=True, timeout=30).stdout
    except subprocess.SubprocessError as exc:
        raise ValueError("cannot read target Git tree: " + " ".join(args[:2])) from exc


def manifest_from_git(repo: Path, ref: str = "origin/main") -> Manifest:
    tree = _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{tree}").strip().decode()
    entries = []
    for entry in _git(repo, "ls-tree", "-rz", tree).split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        _mode, kind, oid = metadata.split()
        if kind == b"blob":
            entries.append((path.decode("utf-8"), oid))
    raw = _git(repo, "cat-file", "--batch", data=b"".join(oid + b"\n" for _, oid in entries))
    files, offset = {}, 0
    for path, _ in entries:
        end = raw.index(b"\n", offset)
        size = int(raw[offset:end].split()[2])
        files[path] = raw[end + 1:end + 1 + size]
        offset = end + size + 2
    return _manifest(files, packaged=False)


def manifest_from_wheel(path: Path) -> Manifest:
    with zipfile.ZipFile(path) as wheel:
        files = {n: wheel.read(n) for n in wheel.namelist() if n.startswith("looper/") and not n.endswith("/")}
    return _manifest(files, packaged=True)


def _pattern_can_match_prefix(pattern: str, prefix: str) -> bool:
    first, sep, _ = pattern.partition("/")
    if not sep:
        return "**" in pattern
    return "**" in first or fnmatchcase(prefix, first)


def _web_needed_outside_web_component(config: Mapping[str, object]) -> bool:
    """Whether any non-web component, alias or non-dist verify pattern can read a file under ``web/``."""
    components = config["components"]
    assert isinstance(components, Mapping)
    for name, spec in components.items():
        if name == "web":
            continue
        if any(_pattern_can_match_prefix(pattern, "web") for pattern in spec["include"]):
            return True
    verify = components["web"].get("verify", ())
    if any(pattern != "web/dist/**" and _pattern_can_match_prefix(pattern, "web") for pattern in verify):
        return True
    aliases = config.get("aliases", {})
    assert isinstance(aliases, Mapping)
    if any(key.split("/", 1)[0] == "web" or dest.split("/", 1)[0] == "web" for key, dest in aliases.items()):
        return True
    return any(path.startswith("web/") for path in SEAT_SOURCES)


def _path_needed_outside_web_component(relative: str, config: Mapping[str, object]) -> bool:
    """Whether ``relative`` (under ``web/``) contributes to anything other than the recorded ``web`` source hash."""
    if not relative.startswith("web/"):
        return True
    if relative in SEAT_SOURCES:
        return True
    aliases = config.get("aliases", {})
    assert isinstance(aliases, Mapping)
    if relative + "/" in aliases or any(relative.startswith(prefix) for prefix in aliases):
        return True
    components = config["components"]
    assert isinstance(components, Mapping)
    for name, spec in components.items():
        if name == "web":
            continue
        if _matches(relative, spec["include"]) and not _matches(relative, spec.get("exclude", ())):
            return True
    verify = components["web"].get("verify", ())
    return not relative.startswith("web/dist/") and _matches(relative, verify)


def _read_directory_entry(root: Path, entry: tuple[Path, bool]) -> tuple[str, bytes] | None:
    path, built = entry
    if built:
        return (path.relative_to(root).as_posix(), path.read_bytes()) if path.is_file() else None
    if path.is_symlink():
        return path.relative_to(root).as_posix(), os.readlink(path).encode()
    if (path.is_file() and "__pycache__" not in path.parts
            and "node_modules" not in path.parts and path.suffix != ".pyc"):
        return path.relative_to(root).as_posix(), path.read_bytes()
    return None


def manifest_from_directory(root: Path) -> Manifest:
    """root is the directory containing looper, never the working directory."""
    record = root / "web/dist" / WEB_SOURCE_RECORD
    recorded_web = _recorded_hash(record.read_bytes()) if record.is_file() else None
    config: dict | None = None
    skip_unneeded_web = False
    include_web = True
    if recorded_web is not None:
        config_path = root / "looper/components.toml"
        config = tomllib.loads((config_path.read_bytes() if config_path.is_file() else CONFIG.read_bytes()).decode())
        include_web = _web_needed_outside_web_component(config)
        skip_unneeded_web = include_web
    entries: list[tuple[Path, bool]] = []
    for path in _source_paths(root, include_web=include_web):
        if skip_unneeded_web and config is not None:
            relative = path.relative_to(root).as_posix()
            if relative.startswith("web/") and not _path_needed_outside_web_component(relative, config):
                continue
        entries.append((path, False))
    # Dashboard assets are generated rather than tracked source inputs.
    entries.extend((path, True) for path in _paths(root / "web/dist"))
    files: dict[str, bytes] = {}
    if entries:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for item in pool.map(lambda entry: _read_directory_entry(root, entry), entries):
                if item is not None:
                    files[item[0]] = item[1]
    if not (root / ".git").exists() and not any(root.glob("looper-*.dist-info/RECORD")):
        files.update(_runtime_files(root))
    return _manifest(files, packaged=not (root / "web").is_dir(), web_source_hash=recorded_web)


@lru_cache(maxsize=1)
def loaded_manifest() -> Manifest:
    """One startup snapshot per interpreter, retained when installed files change."""
    return manifest_from_directory(Path(__file__).resolve().parent.parent)


_loaded_manifest_task: asyncio.Task[Manifest] | None = None


def _finish_loaded_manifest_task(task: asyncio.Task[Manifest]) -> None:
    global _loaded_manifest_task
    if _loaded_manifest_task is task:
        _loaded_manifest_task = None  # loaded_manifest owns the snapshot, not this task.
    if not task.cancelled():
        task.exception()


async def prepare_loaded_manifest() -> Manifest:
    """Share the cold startup read without blocking the server's event loop."""
    global _loaded_manifest_task
    loop = asyncio.get_running_loop()
    if (_loaded_manifest_task is None or _loaded_manifest_task.cancelled()
            or _loaded_manifest_task.get_loop() is not loop):
        _loaded_manifest_task = asyncio.create_task(asyncio.to_thread(loaded_manifest))
        _loaded_manifest_task.add_done_callback(_finish_loaded_manifest_task)
    task = _loaded_manifest_task
    try:
        # A cancelled waiter must not let another caller start a second cold read.
        return await asyncio.shield(task)
    finally:
        if task.done() and _loaded_manifest_task is task:
            _loaded_manifest_task = None  # loaded_manifest owns the snapshot, not this task.


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Record a built dashboard's source identity")
    parser.add_argument("root", type=Path)
    parser.add_argument("dist", type=Path)
    args = parser.parse_args()
    record_web_source(args.root, args.dist)
