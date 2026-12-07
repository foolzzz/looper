#!/usr/bin/env python3
"""Inspect OCI image archives, report build metrics, and check base-image currency.

Subcommands:
  scan-secrets-paths   Fail on secret-shaped patterns or local absolute paths in
                       reachable OCI layout JSON blobs (root/nested indexes,
                       manifests incl. attestation manifests, configs, and JSON
                       layers such as in-toto statements) or non-binary
                       app-layer files up to 10 MiB.
  scan-git-and-creds   Fail on .git entries, leftover wheel/build caches in image
                       layers, or build-time credential patterns (GITHUB_TOKEN,
                       ACTIONS_*, NPM_TOKEN, PIP_* index credentials) in
                       reachable OCI layout JSON blobs.
  report-size          Print per-layer and total compressed image size (decimal MB)
                       and optionally append a Markdown table to a summary file.
  report-timing        Parse a BuildKit --progress=plain warm build log and write
                       cold/warm build times and cache hit rate to a summary file.
  check-base-currency  Compare Dockerfile pinned digests against Docker Hub's
                       current tag digests via anonymous registry HTTP API and
                       warn (without failing) when a base image has moved.
  scan-unbundled-agent-clis
                       Fail when a layer contains a regular file named claude
                       or agy, or when image history records a download of
                       Claude Code or agy. File contents are not scanned.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

OCI_INDEX_MEDIA_TYPES = frozenset({
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
})
OCI_MANIFEST_MEDIA_TYPES = frozenset({
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.artifact.manifest.v1+json",
})
DOCKER_HUB_ACCEPT = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])

# Secret-shaped patterns. Never echo the matched value in findings.
SECRET_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{30,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}")),
    ("credential_url", re.compile(r"https?://[^/\s:@\"']+:[^/\s@\"']+@[^\s\"']+")),
)

# Local developer/runner absolute paths.
MACOS_USER_PATH = re.compile(r"(?:/private)?/Users/[A-Za-z0-9._-]+(?:/|\b)")
WINDOWS_USER_PATH = re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\|\b)")
LINUX_HOME_PATH = re.compile(r"/home/([A-Za-z0-9._-]+)(?:/|\b)")
# Container's own user home is allowed in metadata; placeholder doc examples
# already present in looper source templates are allowed only in app files.
ALLOWED_METADATA_HOMES = frozenset({"looper"})
ALLOWED_APP_FILE_HOMES = frozenset({"looper", "alice", "me"})

# Build-time credential env/arg names that must never leak into image metadata.
BUILD_CREDENTIAL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token_var", re.compile(r"\b(?:GITHUB_TOKEN|GH_TOKEN)\b")),
    ("actions_runtime_var", re.compile(r"\bACTIONS_[A-Z0-9_]+\b")),
    ("npm_token_var", re.compile(r"\b(?:NPM_TOKEN|NODE_AUTH_TOKEN)\b")),
    ("pip_index_cred_var", re.compile(
        r"\bPIP_(?:EXTRA_)?INDEX_URL\b"
        r"|\bPIP_[A-Z0-9_]*(?:TOKEN|PASSWORD|SECRET|AUTH|CREDENTIAL)[A-Z0-9_]*\b"
    )),
    ("credential_url", re.compile(r"https?://[^/\s:@\"']+:[^/\s@\"']+@[^\s\"']+")),
    ("secret_build_arg", re.compile(
        r"\bARG\s+[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL)[A-Z0-9_]*\b"
    )),
)

# Leftover cache / artifact paths that must not exist in any image layer.
FORBIDDEN_LAYER_PREFIXES = (
    "root/.cache/pip",
    "root/.cache/uv",
    "root/.npm",
)
# Python's standard library ships bundled pip/setuptools wheels under ensurepip.
STDLIB_ENSUREPIP_WHEEL_RE = re.compile(r"^usr/local/lib/python\d+\.\d+/ensurepip/_bundled/[^/]+\.whl$")

FROM_PINNED_RE = re.compile(
    r"^\s*FROM\s+(?:--platform=\S+\s+)?(?P<image>[a-zA-Z0-9._/-]+):(?P<tag>[a-zA-Z0-9._-]+)@(?P<digest>sha256:[0-9a-f]{64})(?:\s+AS\s+\S+)?\s*$"
)


@dataclass(frozen=True)
class Finding:
    rule: str
    location: str
    detail: str = ""

    def format(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"[{self.rule}] {self.location}{suffix}"


@dataclass(frozen=True)
class LayerInfo:
    index: int
    digest: str
    compressed_bytes: int
    created_by: str


@dataclass(frozen=True)
class OciImage:
    manifest: dict
    config: dict
    layers: tuple[LayerInfo, ...]
    blobs: dict[str, bytes]
    metadata_docs: tuple[tuple[str, object], ...]


def _normalize_tar_path(name: str) -> str:
    """Strip only leading literal `./` or `/` prefixes, preserving dotfiles like `.git`."""
    while name.startswith("./") or name.startswith("/"):
        name = name[2:] if name.startswith("./") else name[1:]
    return name


def _blob_path(digest: str) -> str:
    algo, _, hex_digest = digest.partition(":")
    if not algo or not hex_digest:
        raise ValueError(f"invalid OCI digest: {digest!r}")
    return f"blobs/{algo}/{hex_digest}"


def _read_blob_json(blobs: dict[str, bytes], digest: str) -> dict:
    path = _blob_path(digest)
    if path not in blobs:
        raise ValueError(f"missing OCI blob {path}")
    return json.loads(blobs[path].decode("utf-8"))


def _resolve_manifest(blobs: dict[str, bytes], descriptor: dict) -> dict:
    doc = _read_blob_json(blobs, descriptor["digest"])
    media_type = descriptor.get("mediaType") or doc.get("mediaType", "")
    if media_type in OCI_INDEX_MEDIA_TYPES or "manifests" in doc:
        candidates = [
            entry for entry in doc.get("manifests", [])
            if entry.get("annotations", {}).get("vnd.docker.reference.type") != "attestation-manifest"
            and entry.get("platform", {}).get("os") != "unknown"
        ]
        if not candidates:
            raise ValueError("OCI index contains no runnable image manifest")
        return _resolve_manifest(blobs, candidates[0])
    if media_type and media_type not in OCI_MANIFEST_MEDIA_TYPES and "layers" not in doc:
        raise ValueError(f"unsupported OCI manifest media type: {media_type!r}")
    return doc


def _media_type_essence(media_type: object) -> str:
    if not isinstance(media_type, str):
        return ""
    return media_type.split(";", 1)[0].strip().lower()


def _is_json_media_type(media_type: object) -> bool:
    """Return True when an OCI/MIME media type identifies a JSON document."""
    essence = _media_type_essence(media_type)
    return essence == "application/json" or essence.endswith("+json")


def _collect_metadata_docs(
    blobs: dict[str, bytes], root_index: dict
) -> tuple[tuple[str, object], ...]:
    """Walk every descriptor reachable from index.json and collect JSON-media-type blobs.

    Follows nested indexes, manifests (including attestation manifests), configs,
    and layers/blobs/subjects whose descriptor mediaType is JSON (for example,
    `application/vnd.in-toto+json`). Blobs with non-JSON or unknown media types
    are not parsed here (image filesystem layers stay with the layer scan).
    """
    docs: list[tuple[str, object]] = [("index", root_index)]
    seen: set[str] = set()
    queue: list[tuple[str, dict]] = []

    def enqueue(role: str, item: object) -> None:
        if isinstance(item, dict) and isinstance(item.get("digest"), str):
            queue.append((role, item))

    def enqueue_many(role: str, items: object) -> None:
        if isinstance(items, list):
            for item in items:
                enqueue(role, item)

    enqueue_many("manifest", root_index.get("manifests"))
    enqueue("subject", root_index.get("subject"))

    while queue:
        role, desc = queue.pop(0)
        digest = desc["digest"]
        if digest in seen:
            continue
        essence = _media_type_essence(desc.get("mediaType"))
        if not _is_json_media_type(essence):
            continue
        seen.add(digest)
        try:
            blob_key = _blob_path(digest)
        except ValueError:
            continue
        blob = blobs.get(blob_key)
        if blob is None:
            continue
        try:
            doc = json.loads(blob.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue

        if isinstance(doc, dict) and (
            essence in OCI_INDEX_MEDIA_TYPES
            or (role in ("manifest", "subject") and "manifests" in doc)
        ):
            docs.append(("index_blob", doc))
            enqueue_many("manifest", doc.get("manifests"))
            enqueue("subject", doc.get("subject"))
        elif isinstance(doc, dict) and (
            essence in OCI_MANIFEST_MEDIA_TYPES
            or (role in ("manifest", "subject") and any(k in doc for k in ("config", "layers", "blobs")))
        ):
            annotations = desc.get("annotations")
            is_att = (
                isinstance(annotations, dict)
                and annotations.get("vnd.docker.reference.type") == "attestation-manifest"
            )
            docs.append(("attestation_manifest" if is_att else "manifest", doc))
            enqueue("config", doc.get("config"))
            enqueue_many("attestation_layer" if is_att else "layer", doc.get("layers"))
            enqueue_many("blob", doc.get("blobs"))
            enqueue("subject", doc.get("subject"))
        elif role == "config":
            docs.append(("config", doc))
        elif essence == "application/vnd.in-toto+json":
            docs.append(("in_toto_statement", doc))
        elif role in ("layer", "attestation_layer"):
            docs.append(("json_layer", doc))
        else:
            docs.append(("json_blob", doc))

    return tuple(docs)


def load_oci_tar(tar_path: Path) -> OciImage:
    """Load an OCI image layout archive exported by BuildKit (`type=oci`)."""
    blobs: dict[str, bytes] = {}
    index_bytes: bytes | None = None
    with tarfile.open(tar_path, "r:*") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            name = _normalize_tar_path(member.name)
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            data = extracted.read()
            if name == "index.json":
                index_bytes = data
            elif name.startswith("blobs/"):
                blobs[name] = data
    if index_bytes is None:
        raise ValueError(f"{tar_path} is missing index.json")
    index = json.loads(index_bytes.decode("utf-8"))
    manifests = index.get("manifests") or []
    if not manifests:
        raise ValueError(f"{tar_path} index.json lists no manifests")
    manifest = _resolve_manifest(blobs, manifests[0])
    config = _read_blob_json(blobs, manifest["config"]["digest"])

    non_empty_history = [
        entry.get("created_by", "")
        for entry in config.get("history", [])
        if not entry.get("empty_layer", False)
    ]
    raw_layers = manifest.get("layers", [])
    layers: list[LayerInfo] = []
    for idx, layer in enumerate(raw_layers):
        created_by = non_empty_history[idx] if idx < len(non_empty_history) else ""
        layers.append(LayerInfo(
            index=idx,
            digest=layer["digest"],
            compressed_bytes=int(layer["size"]),
            created_by=created_by,
        ))
    metadata_docs = _collect_metadata_docs(blobs, index)
    return OciImage(
        manifest=manifest,
        config=config,
        layers=tuple(layers),
        blobs=blobs,
        metadata_docs=metadata_docs,
    )


def _walk_json_strings(obj: object, path: str) -> list[tuple[str, str]]:
    """Recursively collect (location, text) pairs from an OCI JSON metadata document."""
    entries: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for key, value in sorted(obj.items()):
            child = f"{path}.{key}" if path else str(key)
            if isinstance(value, str):
                entries.append((child, f"{key}={value}"))
            else:
                if isinstance(key, str) and key:
                    entries.append((child, key))
                entries.extend(_walk_json_strings(value, child))
    elif isinstance(obj, list):
        if obj and all(isinstance(x, str) for x in obj) and path.endswith((".Entrypoint", ".Cmd", ".OnBuild", ".Shell")):
            entries.append((path, " ".join(obj)))
        for idx, item in enumerate(obj):
            if isinstance(item, str):
                if path.endswith(".Env") and "=" in item:
                    env_key = item.split("=", 1)[0]
                    entries.append((f"{path}[{env_key}]", item))
                else:
                    entries.append((f"{path}[{idx}]", item))
            else:
                entries.extend(_walk_json_strings(item, f"{path}[{idx}]"))
    elif isinstance(obj, str):
        entries.append((path, obj))
    return entries


def _metadata_entries(image: OciImage) -> list[tuple[str, str]]:
    """Collect (location, text) pairs from all reachable OCI JSON metadata documents."""
    entries: list[tuple[str, str]] = []
    for doc_name, doc in image.metadata_docs:
        entries.extend(_walk_json_strings(doc, doc_name))
    return entries


def _find_secrets(text: str, location: str) -> list[Finding]:
    findings: list[Finding] = []
    for rule_name, pattern in SECRET_RULES:
        if pattern.search(text):
            findings.append(Finding(rule_name, location))
    return findings


def _find_local_paths(text: str, location: str, allowed_homes: frozenset[str]) -> list[Finding]:
    findings: list[Finding] = []
    if MACOS_USER_PATH.search(text):
        findings.append(Finding("local_path_macos", location))
    if WINDOWS_USER_PATH.search(text):
        findings.append(Finding("local_path_windows", location))
    for match in LINUX_HOME_PATH.finditer(text):
        user = match.group(1)
        if user not in allowed_homes:
            findings.append(Finding("local_path_linux_home", location, f"/home/{user}"))
            break
    return findings


def _select_app_layers(layers: tuple[LayerInfo, ...]) -> list[LayerInfo]:
    """Select layers added by our application build (skipping base/apt/pg/deps).

    If the image does not look like the full Looper runtime (for example in a
    synthetic unit-test OCI archive), scan every layer so no positive control
    can be missed.
    """
    if not layers:
        return []
    # Find the index of our first Dockerfile runtime layer (apt-get or deps or looper).
    looper_start: int | None = None
    for layer in layers:
        cmd = layer.created_by
        if (
            "libgssapi-krb5-2" in cmd
            or "pg-export" in cmd
            or "requirements.txt" in cmd
            or "looper" in cmd
        ):
            looper_start = layer.index
            break
    if looper_start is None:
        return list(layers)

    selected: list[LayerInfo] = []
    for layer in layers[looper_start:]:
        cmd = layer.created_by
        # Skip system package install, PG client binary copy, third-party pip deps,
        # and user creation layers — scan the app wheel layer and any extra COPY/RUN.
        is_infra = (
            ("apt-get install" in cmd and "ca-certificates" in cmd)
            or ("/pg-export/" in cmd)
            or ("ldconfig" in cmd and "pg_dump" in cmd)
            or ("pip install" in cmd and "/tmp/requirements.txt" in cmd)
            or ("groupadd" in cmd and "useradd" in cmd and "/var/lib/looper" in cmd)
        )
        if not is_infra:
            selected.append(layer)
    if not selected:
        selected.append(layers[-1])
    return selected


def _iter_layer_members(image: OciImage, layer: LayerInfo):
    blob = image.blobs.get(_blob_path(layer.digest))
    if blob is None:
        raise ValueError(f"missing blob for layer {layer.index}: {layer.digest}")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:*") as layer_tar:
        for member in layer_tar.getmembers():
            yield layer_tar, member


def scan_secrets_and_paths(image: OciImage) -> list[Finding]:
    """Check (f): no secret-shaped patterns or local absolute paths in scanned metadata/app files."""
    findings: list[Finding] = []
    for location, text in _metadata_entries(image):
        findings.extend(_find_secrets(text, location))
        findings.extend(_find_local_paths(text, location, ALLOWED_METADATA_HOMES))

    for layer in _select_app_layers(image.layers):
        for layer_tar, member in _iter_layer_members(image, layer):
            rel = _normalize_tar_path(member.name)
            # The published DSH package ships example paths and sample strings in
            # its docs, tests and dependencies. Those are not build credentials.
            # Cache prefixes under this tree are still rejected separately.
            if rel == "opt/looper-dsh" or rel.startswith("opt/looper-dsh/"):
                continue
            if not member.isfile() or member.size == 0 or member.size > 10 * 1024 * 1024:
                continue
            extracted = layer_tar.extractfile(member)
            if extracted is None:
                continue
            raw = extracted.read()
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="ignore")
            loc = f"layer[{layer.index}]:/{rel}"
            findings.extend(_find_secrets(text, loc))
            findings.extend(_find_local_paths(text, loc, ALLOWED_APP_FILE_HOMES))
    return findings


def scan_git_and_credentials(image: OciImage) -> list[Finding]:
    """Check (i): no .git entries, leftover wheels/caches, or build credentials in scanned metadata."""
    findings: list[Finding] = []

    for location, text in _metadata_entries(image):
        for rule_name, pattern in BUILD_CREDENTIAL_RULES:
            if pattern.search(text):
                findings.append(Finding(rule_name, location))

    for layer in image.layers:
        for _layer_tar, member in _iter_layer_members(image, layer):
            rel = _normalize_tar_path(member.name)
            parts = [p for p in rel.split("/") if p]
            if ".git" in parts:
                findings.append(Finding("git_metadata_in_image", f"layer[{layer.index}]:/{rel}"))
            if rel.endswith(".whl") and not STDLIB_ENSUREPIP_WHEEL_RE.match(rel):
                findings.append(Finding("wheel_left_in_image", f"layer[{layer.index}]:/{rel}"))
            for prefix in FORBIDDEN_LAYER_PREFIXES:
                if rel == prefix or rel.startswith(prefix + "/"):
                    findings.append(Finding("build_cache_in_image", f"layer[{layer.index}]:/{rel}"))
                    break
    return findings


UNBUNDLED_CLI_BASENAMES = frozenset({"claude", "agy"})
UNBUNDLED_HISTORY_MARKERS = (
    "downloads.claude.ai",
    "claude-code-releases",
    "claude.ai/install.sh",
    "antigravity.google",
    "agy_cli_linux",
    "google-antigravity/antigravity-cli",
    "@anthropic-ai/claude-code",
    "storage.googleapis.com/claude-code-dist",
)


def scan_unbundled_agent_clis(image: OciImage) -> list[Finding]:
    """Fail when Claude Code or agy was copied into a layer or downloaded in history.

    History includes empty layers. Regular-file basenames must be exactly
    ``claude`` or ``agy``; ``claude_code.py`` is not a match. File contents are
    not read, so the manifest's recorded URLs do not trip this check.
    """
    findings: list[Finding] = []
    history = image.config.get("history") or []
    for index, entry in enumerate(history):
        if not isinstance(entry, dict):
            continue
        created = entry.get("created_by") or ""
        for marker in UNBUNDLED_HISTORY_MARKERS:
            if marker in created:
                findings.append(Finding("unbundled_cli_download", f"history[{index}]", marker))
                break
    for layer in image.layers:
        for _layer_tar, member in _iter_layer_members(image, layer):
            if not member.isfile():
                continue
            basename = _normalize_tar_path(member.name).rsplit("/", 1)[-1]
            if basename in UNBUNDLED_CLI_BASENAMES:
                findings.append(Finding(
                    "unbundled_cli_binary",
                    f"layer[{layer.index}]:/{_normalize_tar_path(member.name)}",
                    basename,
                ))
    return findings


def _short_command(created_by: str, limit: int = 72) -> str:
    cleaned = " ".join(created_by.replace("|", "\\|").split())
    if len(cleaned) <= limit:
        return cleaned or "(base layer)"
    return cleaned[: limit - 3] + "..."


def format_size_report(image: OciImage) -> str:
    """Format compressed per-layer size summary in decimal MB."""
    total_compressed = sum(layer.compressed_bytes for layer in image.layers)
    lines = [
        "### Image Size (amd64, decimal MB)",
        "",
        "| Layer | Compressed (MB) | Instruction |",
        "| --- | ---: | --- |",
    ]
    for layer in image.layers:
        comp_mb = layer.compressed_bytes / 1_000_000
        lines.append(
            f"| {layer.index} | {comp_mb:.2f} | `{_short_command(layer.created_by)}` |"
        )
    lines.append(
        f"| **Total** | **{total_compressed / 1_000_000:.2f}** | "
        f"{len(image.layers)} layers |"
    )
    lines.append("")
    return "\n".join(lines)


def parse_buildkit_cache_stats(log_text: str) -> tuple[int, int]:
    """Return (cached_steps, total_steps) from BuildKit `--progress=plain` output."""
    stage_steps: set[str] = set()
    cached_steps: set[str] = set()
    done_steps: set[str] = set()
    step_def_re = re.compile(r"^#(\d+)\s+\[([^\]]+)\]")
    step_cached_re = re.compile(r"^#(\d+)\s+CACHED\b")
    step_done_re = re.compile(r"^#(\d+)\s+DONE\b")
    for line in log_text.splitlines():
        m_def = step_def_re.match(line)
        if m_def:
            step_id, bracket = m_def.group(1), m_def.group(2)
            if not bracket.startswith("internal") and not bracket.startswith("auth"):
                stage_steps.add(step_id)
            continue
        m_cached = step_cached_re.match(line)
        if m_cached:
            cached_steps.add(m_cached.group(1))
            continue
        m_done = step_done_re.match(line)
        if m_done:
            done_steps.add(m_done.group(1))
    relevant_total = stage_steps & (cached_steps | done_steps)
    relevant_cached = stage_steps & cached_steps
    return len(relevant_cached), len(relevant_total)


def format_timing_report(cold_seconds: float, warm_seconds: float, warm_logs: list[str]) -> str:
    cached = 0
    total = 0
    for log_text in warm_logs:
        c, t = parse_buildkit_cache_stats(log_text)
        cached += c
        total += t
    hit_str = f"{cached}/{total} ({(100.0 * cached / total):.1f}%)" if total > 0 else "n/a"
    lines = [
        "### Build Timing (amd64)",
        "",
        "| Build | Duration | Notes |",
        "| --- | ---: | --- |",
        f"| Cold (first in job) | {cold_seconds:.1f}s ({cold_seconds / 60:.2f} min) | wheel + runtime |",
        f"| Warm (second in job) | {warm_seconds:.1f}s ({warm_seconds / 60:.2f} min) | BuildKit cache hits: {hit_str} |",
        "",
    ]
    return "\n".join(lines)


@dataclass(frozen=True)
class PinnedImage:
    image: str
    tag: str
    digest: str

    @property
    def docker_hub_repo(self) -> str:
        return self.image if "/" in self.image else f"library/{self.image}"


def parse_pinned_base_images(dockerfile_text: str) -> list[PinnedImage]:
    """Extract deduplicated pinned FROM references from a Dockerfile."""
    seen: set[tuple[str, str, str]] = set()
    result: list[PinnedImage] = []
    for line in dockerfile_text.splitlines():
        match = FROM_PINNED_RE.match(line)
        if not match:
            continue
        item = PinnedImage(match.group("image"), match.group("tag"), match.group("digest"))
        key = (item.image, item.tag, item.digest)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def fetch_docker_hub_digest(
    repo: str,
    tag: str,
    *,
    urlopen: Callable[..., object] = urllib.request.urlopen,
) -> str:
    """Read the current manifest/index digest from Docker Hub's Registry HTTP API."""
    token_url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    with urlopen(token_url, timeout=20) as resp:  # type: ignore[attr-defined]
        token = json.loads(resp.read().decode("utf-8"))["token"]
    manifest_url = f"https://registry-1.docker.io/v2/{repo}/manifests/{tag}"
    req = urllib.request.Request(
        manifest_url,
        method="HEAD",
        headers={"Authorization": f"Bearer {token}", "Accept": DOCKER_HUB_ACCEPT},
    )
    with urlopen(req, timeout=20) as resp:  # type: ignore[attr-defined]
        digest = resp.headers.get("Docker-Content-Digest")
    if not digest or not digest.startswith("sha256:"):
        raise ValueError(f"Docker Hub did not return Docker-Content-Digest for {repo}:{tag}")
    return digest


def check_base_currency(
    dockerfile_text: str,
    *,
    fetch_digest: Callable[[str, str], str] = fetch_docker_hub_digest,
) -> tuple[list[str], str]:
    """Compare Dockerfile pinned digests against current registry digests.

    Returns (warnings, markdown_summary). Never raises on moved digests.
    """
    pinned = parse_pinned_base_images(dockerfile_text)
    warnings: list[str] = []
    rows: list[str] = []
    for item in pinned:
        ref = f"{item.image}:{item.tag}"
        try:
            current = fetch_digest(item.docker_hub_repo, item.tag)
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, OSError) as exc:
            msg = f"Could not verify current digest for {ref}: {exc}"
            warnings.append(msg)
            rows.append(f"| `{ref}` | `{item.digest[:19]}...` | unavailable | WARNING (check failed) |")
            continue
        if current == item.digest:
            rows.append(f"| `{ref}` | `{item.digest[:19]}...` | `{current[:19]}...` | current |")
        else:
            msg = f"Base image {ref} has moved: pinned {item.digest} != current {current}"
            warnings.append(msg)
            rows.append(f"| `{ref}` | `{item.digest[:19]}...` | `{current[:19]}...` | **WARNING (moved)** |")

    lines = ["### Base Image Digest Currency", ""]
    if warnings:
        lines.append("> [!WARNING]")
        for warn in warnings:
            lines.append(f"> {warn}")
        lines.append("")
    lines.extend([
        "| Image | Pinned digest | Current digest | Status |",
        "| --- | --- | --- | --- |",
        *rows,
        "",
    ])
    return warnings, "\n".join(lines)


def _append_summary(summary_file: Path | None, markdown: str) -> None:
    if summary_file is None:
        return
    with summary_file.open("a", encoding="utf-8") as fh:
        fh.write(markdown)
        if not markdown.endswith("\n"):
            fh.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_sec = sub.add_parser("scan-secrets-paths")
    p_sec.add_argument("oci_tar", type=Path)

    p_git = sub.add_parser("scan-git-and-creds")
    p_git.add_argument("oci_tar", type=Path)

    p_size = sub.add_parser("report-size")
    p_size.add_argument("oci_tar", type=Path)
    p_size.add_argument("--summary-file", type=Path, default=None)

    p_time = sub.add_parser("report-timing")
    p_time.add_argument("--cold-seconds", type=float, required=True)
    p_time.add_argument("--warm-seconds", type=float, required=True)
    p_time.add_argument("--warm-log", type=Path, action="append", required=True)
    p_time.add_argument("--summary-file", type=Path, default=None)

    p_curr = sub.add_parser("check-base-currency")
    p_curr.add_argument("--dockerfile", type=Path, required=True)
    p_curr.add_argument("--summary-file", type=Path, default=None)

    p_unbundled = sub.add_parser("scan-unbundled-agent-clis")
    p_unbundled.add_argument("oci_tar", type=Path)

    args = parser.parse_args(argv)

    if args.command == "scan-secrets-paths":
        image = load_oci_tar(args.oci_tar)
        findings = scan_secrets_and_paths(image)
        if findings:
            print(f"FAIL: found {len(findings)} secret/path violation(s) in image:", file=sys.stderr)
            for finding in findings:
                print(f"  - {finding.format()}", file=sys.stderr)
            return 1
        print("PASS: no matched secret patterns or local absolute paths found in scanned OCI metadata or app-layer files")
        return 0

    if args.command == "scan-git-and-creds":
        image = load_oci_tar(args.oci_tar)
        findings = scan_git_and_credentials(image)
        if findings:
            print(f"FAIL: found {len(findings)} .git / build-credential / leftover-artifact violation(s):", file=sys.stderr)
            for finding in findings:
                print(f"  - {finding.format()}", file=sys.stderr)
            return 1
        print("PASS: no .git entries, leftover wheels/caches, or matched build-credential patterns found in scanned layers or OCI metadata")
        return 0

    if args.command == "report-size":
        image = load_oci_tar(args.oci_tar)
        report = format_size_report(image)
        print(report)
        _append_summary(args.summary_file, report)
        return 0

    if args.command == "report-timing":
        warm_logs = [p.read_text(encoding="utf-8", errors="replace") for p in args.warm_log]
        report = format_timing_report(args.cold_seconds, args.warm_seconds, warm_logs)
        print(report)
        _append_summary(args.summary_file, report)
        return 0

    if args.command == "scan-unbundled-agent-clis":
        image = load_oci_tar(args.oci_tar)
        findings = scan_unbundled_agent_clis(image)
        if findings:
            print(f"FAIL: found {len(findings)} Claude Code or agy image violation(s):", file=sys.stderr)
            for finding in findings:
                print(f"  - {finding.format()}", file=sys.stderr)
            return 1
        print("PASS: no Claude Code or agy binary in image layers, and no download of them in image history")
        return 0

    if args.command == "check-base-currency":
        dockerfile_text = args.dockerfile.read_text(encoding="utf-8")
        warnings, report = check_base_currency(dockerfile_text)
        for warn in warnings:
            print(f"::warning::{warn}")
        print(report)
        _append_summary(args.summary_file, report)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
