"""Tests for the Docker image scanner, base-image currency check, Dockerfile, .dockerignore, and workflow."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import posixpath
import re
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import check_docker_image as scanner  # noqa: E402


def _make_layer_tar(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue())


def _make_oci_tar(
    dest: Path,
    *,
    layers: list[tuple[str, dict[str, bytes]]],
    env: list[str] | None = None,
    labels: dict[str, str] | None = None,
    extra_history: list[str | dict] | None = None,
    extra_config: dict | None = None,
    extra_top_config: dict | None = None,
    manifest_annotations: dict[str, str] | None = None,
    index_annotations: dict[str, str] | None = None,
    descriptor_annotations: dict[str, str] | None = None,
    nested_index: bool = False,
    attestation_statements: list[tuple[str, bytes]] | None = None,
    attestation_config: dict | None = None,
    nested_extra_config: dict | None = None,
) -> Path:
    blobs: dict[str, bytes] = {}

    def put_blob(data: bytes) -> tuple[str, int]:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        blobs[f"blobs/sha256/{digest.split(':', 1)[1]}"] = data
        return digest, len(data)

    manifest_layers = []
    history = []
    for created_by, files in layers:
        blob = _make_layer_tar(files)
        digest, size = put_blob(blob)
        manifest_layers.append({
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
            "digest": digest,
            "size": size,
        })
        history.append({"created_by": created_by})
    for entry in extra_history or []:
        if isinstance(entry, dict):
            history.append(entry)
        else:
            history.append({"created_by": entry, "empty_layer": True})

    inner_cfg = {
        "Env": env if env is not None else ["PATH=/usr/local/bin:/usr/bin:/bin", "TZ=UTC"],
        "Labels": labels if labels is not None else {"org.opencontainers.image.source": "https://github.com/foolzzz/looper"},
        "Entrypoint": ["looper"],
        "Cmd": ["serve", "--runtime-root", "/var/lib/looper"],
        "User": "10001:10001",
    }
    if extra_config:
        inner_cfg.update(extra_config)

    config_doc = {
        "architecture": "amd64",
        "os": "linux",
        "config": inner_cfg,
        "history": history,
    }
    if extra_top_config:
        config_doc.update(extra_top_config)

    cfg_digest, cfg_size = put_blob(json.dumps(config_doc).encode("utf-8"))
    manifest_doc: dict = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": cfg_digest,
            "size": cfg_size,
        },
        "layers": manifest_layers,
    }
    if manifest_annotations:
        manifest_doc["annotations"] = manifest_annotations
    man_digest, man_size = put_blob(json.dumps(manifest_doc).encode("utf-8"))

    if nested_index:
        att_cfg_doc = attestation_config if attestation_config is not None else {}
        att_cfg_digest, att_cfg_size = put_blob(json.dumps(att_cfg_doc).encode("utf-8"))
        default_statement = json.dumps({
            "_type": "https://in-toto.io/Statement/v0.1",
            "predicateType": "https://slsa.dev/provenance/v0.2",
            "subject": [{"name": "pkg:oci/looper", "digest": {"sha256": man_digest.split(":", 1)[1]}}],
            "predicate": {
                "buildType": "https://mobyproject.org/buildkit@v1",
                "invocation": {"environment": {"platform": "linux/amd64"}},
            },
        }).encode("utf-8")
        att_layer_specs = (
            attestation_statements
            if attestation_statements is not None
            else [("application/vnd.in-toto+json", default_statement)]
        )
        att_layers = []
        for media_type, raw_bytes in att_layer_specs:
            stmt_digest, stmt_size = put_blob(raw_bytes)
            att_layers.append({
                "mediaType": media_type,
                "digest": stmt_digest,
                "size": stmt_size,
                "annotations": {"in-toto.io/predicate-type": "https://slsa.dev/provenance/v0.2"},
            })
        att_manifest = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": (
                    "application/vnd.oci.empty.v1+json"
                    if attestation_config is None
                    else "application/vnd.oci.image.config.v1+json"
                ),
                "digest": att_cfg_digest,
                "size": att_cfg_size,
            },
            "layers": att_layers,
            "subject": {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": man_digest,
                "size": man_size,
            },
        }
        att_digest, att_size = put_blob(json.dumps(att_manifest).encode("utf-8"))
        man_desc: dict = {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": man_digest,
            "size": man_size,
            "platform": {"os": "linux", "architecture": "amd64"},
        }
        if descriptor_annotations:
            man_desc["annotations"] = descriptor_annotations
        outer_manifests: list[dict] = [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": att_digest,
                "size": att_size,
                "platform": {"os": "unknown", "architecture": "unknown"},
                "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
            },
            man_desc,
        ]
        if nested_extra_config is not None:
            extra_cfg_digest, extra_cfg_size = put_blob(json.dumps(nested_extra_config).encode("utf-8"))
            extra_man_doc = {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": extra_cfg_digest,
                    "size": extra_cfg_size,
                },
                "layers": [],
            }
            extra_man_digest, extra_man_size = put_blob(json.dumps(extra_man_doc).encode("utf-8"))
            inner_idx_doc = {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": [{
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": extra_man_digest,
                    "size": extra_man_size,
                    "platform": {"os": "linux", "architecture": "arm64"},
                }],
            }
            inner_idx_digest, inner_idx_size = put_blob(json.dumps(inner_idx_doc).encode("utf-8"))
            outer_manifests.append({
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": inner_idx_digest,
                "size": inner_idx_size,
            })
        outer_index: dict = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": outer_manifests,
        }
        if index_annotations:
            outer_index["annotations"] = index_annotations
        idx_digest, idx_size = put_blob(json.dumps(outer_index).encode("utf-8"))
        root_index: dict = {
            "schemaVersion": 2,
            "manifests": [{
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": idx_digest,
                "size": idx_size,
            }],
        }
    else:
        man_desc = {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": man_digest,
            "size": man_size,
        }
        if descriptor_annotations:
            man_desc["annotations"] = descriptor_annotations
        root_index = {
            "schemaVersion": 2,
            "manifests": [man_desc],
        }
        if index_annotations:
            root_index["annotations"] = index_annotations

    with tarfile.open(dest, "w") as out:
        for name, data in [("index.json", json.dumps(root_index).encode("utf-8")), *blobs.items()]:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            out.addfile(info, io.BytesIO(data))
    return dest


def _clean_layers() -> list[tuple[str, dict[str, bytes]]]:
    return [
        ("ADD debian-rootfs.tar.xz /", {
            "etc/os-release": b"ID=debian\n",
            "usr/local/lib/python3.11/ensurepip/_bundled/pip-24.0-py3-none-any.whl": b"PK",
        }),
        ("RUN useradd --home-dir /home/looper looper && install -d /var/lib/looper", {"etc/passwd": b"looper:x:10001:10001::/home/looper:/usr/sbin/nologin\n"}),
        ("RUN pip install --no-deps looper.whl", {"usr/share/looper/wheel.sha256": b"a" * 64 + b"  looper-2.15.62-py3-none-any.whl\n"}),
    ]


@pytest.fixture(scope="module")
def clean_oci(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _make_oci_tar(tmp_path_factory.mktemp("oci") / "clean.oci.tar", layers=_clean_layers(), nested_index=True)


def _docker_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a Docker .dockerignore pattern (supporting *, ?, **) to a full-match regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i : i + 2] == "**":
            if i + 2 < n and pattern[i + 2] == "/":
                out.append("(?:.+/)?")
                i += 3
            elif i > 0 and pattern[i - 1] == "/" and i + 2 == n:
                out.append(".*")
                i += 2
            else:
                out.append(".*")
                i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _parse_dockerignore(text: str) -> list[tuple[bool, str, re.Pattern[str]]]:
    """Parse .dockerignore into (is_negation, raw_pattern, compiled_regex) rules."""
    rules: list[tuple[bool, str, re.Pattern[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        is_negation = line.startswith("!")
        pat = line[1:].strip() if is_negation else line
        norm = posixpath.normpath(pat).lstrip("/")
        if norm in ("", "."):
            continue
        rules.append((is_negation, pat, _docker_pattern_to_regex(norm)))
    return rules


def _dockerignore_excludes(rules: list[tuple[bool, str, re.Pattern[str]]], rel_path: str) -> bool:
    """Evaluate Docker .dockerignore rules (last match wins, matching path or any ancestor)."""
    norm = posixpath.normpath(rel_path).lstrip("/")
    parts = norm.split("/")
    candidates = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    excluded = False
    for is_negation, _raw, regex in rules:
        if any(regex.match(cand) for cand in candidates):
            excluded = not is_negation
    return excluded


def _dockerfile_logical_lines(text: str) -> list[str]:
    """Join backslash-continued Dockerfile instructions into logical lines."""
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1] + " "
        else:
            buf += stripped
            logical.append(buf.strip())
            buf = ""
    if buf.strip():
        logical.append(buf.strip())
    return logical


def test_clean_oci_image_passes_both_scans_and_reports_size(clean_oci: Path, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"

    assert scanner.main(["scan-secrets-paths", str(clean_oci)]) == 0
    assert scanner.main(["scan-git-and-creds", str(clean_oci)]) == 0
    assert scanner.main(["report-size", str(clean_oci), "--summary-file", str(summary)]) == 0

    text = summary.read_text(encoding="utf-8")
    assert "### Image Size (amd64, decimal MB)" in text
    assert "| **Total** |" in text
    assert "Uncompressed" not in text


@pytest.mark.parametrize("rule,payload", [
    ("github_token", "token = ghp_" + "A1b2C3d4E5" * 4),
    ("api_key_sk", "key = sk-" + "abcdef1234567890ABCD"),
    ("aws_access_key", "aws = AKIA" + "0123456789ABCDEF"),
    ("pem_private_key", "-----BEGIN RSA PRIVATE KEY-----\nabc\n"),
    ("credential_url", "https://deploy:s3cr3tp4ss@registry.example.com/simple"),
    ("local_path_macos", "/Users/example/work/looper"),
    ("local_path_linux_home", "/home/runner/work/looper/looper"),
    ("local_path_windows", r"C:\Users\developer\looper"),
])
def test_secrets_and_paths_positive_controls_fire_in_app_layer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rule: str, payload: str,
) -> None:
    layers = [*_clean_layers(), ("COPY leaked.txt /var/lib/looper/leaked.txt", {"var/lib/looper/leaked.txt": payload.encode()})]
    oci = _make_oci_tar(tmp_path / "leaked.oci.tar", layers=layers)

    assert scanner.main(["scan-secrets-paths", str(oci)]) == 1
    err = capsys.readouterr().err
    assert f"[{rule}]" in err
    assert "leaked.txt" in err
    if rule not in ("local_path_macos", "local_path_linux_home", "local_path_windows"):
        assert payload not in err  # never echo the secret itself


@pytest.mark.parametrize("where,kwargs,expected_rule", [
    ("env", {"env": ["LEAK=ghp_" + "Z9y8X7w6V5" * 4]}, "github_token"),
    ("label", {"labels": {"org.example.build_dir": "/Users/example/src/looper"}}, "local_path_macos"),
    ("history_created_by", {"extra_history": ["RUN echo /home/ci-runner/workspace"]}, "local_path_linux_home"),
    ("history_comment", {"extra_history": [{"created_by": "RUN true", "comment": "ghp_" + "A1b2C3d4E5" * 4, "empty_layer": True}]}, "github_token"),
    ("manifest_annotation", {"manifest_annotations": {"org.example.secret": "ghp_" + "B2c3D4e5F6" * 4}}, "github_token"),
    ("index_annotation", {"index_annotations": {"org.example.secret": "sk-" + "abcdef1234567890ABCD"}, "nested_index": True}, "api_key_sk"),
    ("descriptor_annotation", {"descriptor_annotations": {"org.example.path": "/Users/example/looper"}, "nested_index": True}, "local_path_macos"),
    ("config_working_dir", {"extra_config": {"WorkingDir": "/Users/example/work/looper"}}, "local_path_macos"),
    ("config_author", {"extra_top_config": {"author": "ci <ghp_" + "C3d4E5f6G7" * 4 + ">"}}, "github_token"),
    (
        "in_toto_statement_local_path",
        {
            "nested_index": True,
            "attestation_statements": [(
                "application/vnd.in-toto+json",
                json.dumps({
                    "_type": "https://in-toto.io/Statement/v0.1",
                    "predicateType": "https://slsa.dev/provenance/v0.2",
                    "predicate": {"invocation": {"configSource": {"uri": "file:///Users/example/work/looper"}}},
                }).encode("utf-8"),
            )],
        },
        "local_path_macos",
    ),
    (
        "in_toto_statement_secret",
        {
            "nested_index": True,
            "attestation_statements": [(
                "application/vnd.in-toto+json; charset=utf-8",
                json.dumps({
                    "_type": "https://in-toto.io/Statement/v0.1",
                    "predicate": {"invocation": {"parameters": {"token": "ghp_" + "D4e5F6g7H8" * 4}}},
                }).encode("utf-8"),
            )],
        },
        "github_token",
    ),
    (
        "attestation_config_local_path",
        {
            "nested_index": True,
            "attestation_config": {"config": {"WorkingDir": "/home/ci-runner/src"}},
        },
        "local_path_linux_home",
    ),
    (
        "nested_index_config_local_path",
        {
            "nested_index": True,
            "nested_extra_config": {
                "architecture": "arm64",
                "os": "linux",
                "config": {"Labels": {"org.example.src": "/Users/example/nested-looper"}},
            },
        },
        "local_path_macos",
    ),
    (
        "nested_index_config_secret",
        {
            "nested_index": True,
            "nested_extra_config": {
                "architecture": "arm64",
                "os": "linux",
                "config": {"Env": ["LEAK=sk-" + "abcdef1234567890ABCD"]},
            },
        },
        "api_key_sk",
    ),
])
def test_secrets_and_paths_positive_controls_fire_in_all_oci_metadata(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], where: str, kwargs: dict, expected_rule: str,
) -> None:
    oci = _make_oci_tar(tmp_path / f"{where}.oci.tar", layers=_clean_layers(), **kwargs)
    assert scanner.main(["scan-secrets-paths", str(oci)]) == 1
    assert f"[{expected_rule}]" in capsys.readouterr().err


@pytest.mark.parametrize("name,layers,kwargs,expected_rule", [
    ("root_git_file", [("COPY . /", {".git": b"gitdir: /work/.git\n"})], {}, "git_metadata_in_image"),
    ("root_dot_slash_git_file", [("COPY . /", {"./.git": b"gitdir: /work/.git\n"})], {}, "git_metadata_in_image"),
    ("root_git_head", [("COPY . /", {".git/HEAD": b"ref: refs/heads/main\n"})], {}, "git_metadata_in_image"),
    ("root_dot_slash_git_head", [("COPY . /", {"./.git/HEAD": b"ref: refs/heads/main\n"})], {}, "git_metadata_in_image"),
    ("nested_git_head", [("ADD base", {"a/.git/HEAD": b"ref: refs/heads/main\n"})], {}, "git_metadata_in_image"),
    ("nested_git_file", [("COPY . /app", {"app/.git": b"gitdir: /work/.git/worktrees/x\n"})], {}, "git_metadata_in_image"),
    ("leftover_whl", [("RUN pip", {"tmp/looper-2.15.62-py3-none-any.whl": b"PK"})], {}, "wheel_left_in_image"),
    ("pip_cache", [("RUN pip", {"root/.cache/pip/http/x": b"x"})], {}, "build_cache_in_image"),
    ("uv_cache", [("RUN uv", {"root/.cache/uv/wheels/x": b"x"})], {}, "build_cache_in_image"),
    ("npm_cache", [("RUN npm", {"root/.npm/_cacache/x": b"x"})], {}, "build_cache_in_image"),
    ("github_token_env", _clean_layers(), {"env": ["GITHUB_TOKEN=abc"]}, "github_token_var"),
    ("actions_env", _clean_layers(), {"env": ["ACTIONS_RUNTIME_TOKEN=abc"]}, "actions_runtime_var"),
    ("npm_token_history", _clean_layers(), {"extra_history": ["ARG NPM_TOKEN"]}, "npm_token_var"),
    ("pip_index_history", _clean_layers(), {"extra_history": ["ENV PIP_INDEX_URL=https://u:p@pypi.invalid/simple"]}, "pip_index_cred_var"),
    ("manifest_annotation_cred", _clean_layers(), {"manifest_annotations": {"org.example.build": "GITHUB_TOKEN=abc"}}, "github_token_var"),
    ("index_annotation_cred", _clean_layers(), {"index_annotations": {"org.example.build": "ACTIONS_RUNTIME_TOKEN=abc"}, "nested_index": True}, "actions_runtime_var"),
    ("history_comment_cred", _clean_layers(), {"extra_history": [{"created_by": "RUN true", "comment": "NPM_TOKEN=abc", "empty_layer": True}]}, "npm_token_var"),
    (
        "in_toto_statement_cred",
        _clean_layers(),
        {
            "nested_index": True,
            "attestation_statements": [(
                "application/vnd.in-toto+json",
                json.dumps({
                    "_type": "https://in-toto.io/Statement/v0.1",
                    "predicate": {"invocation": {"parameters": {"args": {"GITHUB_TOKEN": "redacted"}}}},
                }).encode("utf-8"),
            )],
        },
        "github_token_var",
    ),
    (
        "nested_index_config_cred",
        _clean_layers(),
        {
            "nested_index": True,
            "nested_extra_config": {
                "architecture": "arm64",
                "os": "linux",
                "config": {"Env": ["ACTIONS_RUNTIME_TOKEN=abc"]},
            },
        },
        "actions_runtime_var",
    ),
])
def test_git_and_build_credentials_positive_controls_fire(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, layers: list[tuple[str, dict[str, bytes]]], kwargs: dict, expected_rule: str,
) -> None:
    oci = _make_oci_tar(tmp_path / f"{name}.oci.tar", layers=layers, **kwargs)
    assert scanner.main(["scan-git-and-creds", str(oci)]) == 1
    assert f"[{expected_rule}]" in capsys.readouterr().err


@pytest.mark.parametrize("safe_path", [".gitignore", "./.gitignore", "x.git", "./x.git", "a/.gitignore", "a/x.git"])
def test_non_git_dot_and_suffix_names_are_not_flagged(tmp_path: Path, safe_path: str) -> None:
    oci = _make_oci_tar(tmp_path / "safe.oci.tar", layers=[("COPY . /", {safe_path: b"ok\n"})])
    assert scanner.main(["scan-git-and-creds", str(oci)]) == 0


def test_non_json_media_type_blobs_are_not_parsed_as_metadata(tmp_path: Path) -> None:
    opaque_json_like = json.dumps({"path": "/Users/example/opaque", "env": "GITHUB_TOKEN=abc"}).encode("utf-8")
    oci = _make_oci_tar(
        tmp_path / "opaque.oci.tar",
        layers=_clean_layers(),
        nested_index=True,
        attestation_statements=[
            ("application/vnd.example.opaque", opaque_json_like),
            ("application/octet-stream", b"\xff\xfe\x00\x01not-json"),
        ],
    )
    assert scanner.main(["scan-secrets-paths", str(oci)]) == 0
    assert scanner.main(["scan-git-and-creds", str(oci)]) == 0


def test_real_looper_sources_have_zero_scanner_false_positives() -> None:
    findings: list[scanner.Finding] = []
    for base in (ROOT / "looper", ROOT / "runners"):
        for path in sorted(base.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            raw = path.read_bytes()
            if b"\x00" in raw[:8192]:
                continue
            text = raw.decode("utf-8", errors="ignore")
            rel = path.relative_to(ROOT).as_posix()
            findings.extend(scanner._find_secrets(text, rel))
            findings.extend(scanner._find_local_paths(text, rel, scanner.ALLOWED_APP_FILE_HOMES))
    assert not findings, [f.format() for f in findings]


def test_buildkit_timing_parser_and_base_currency_warning(tmp_path: Path) -> None:
    log = "\n".join([
        "#1 [internal] load build definition from Dockerfile",
        "#1 DONE 0.0s",
        "#2 [runtime 1/6] FROM python:3.11-slim-bookworm@sha256:" + "0" * 64,
        "#2 CACHED",
        "#3 [runtime 2/6] RUN apt-get update",
        "#3 CACHED",
        "#4 [runtime 3/6] RUN pip install --no-deps",
        "#4 DONE 2.1s",
    ])
    assert scanner.parse_buildkit_cache_stats(log) == (2, 3)
    log1, log2 = tmp_path / "warm1.log", tmp_path / "warm2.log"
    log1.write_text(log, encoding="utf-8")
    log2.write_text(log, encoding="utf-8")
    timing_summary = tmp_path / "timing.md"
    assert scanner.main([
        "report-timing", "--cold-seconds", "120", "--warm-seconds", "15",
        "--warm-log", str(log1), "--warm-log", str(log2),
        "--summary-file", str(timing_summary),
    ]) == 0
    assert "4/6 (66.7%)" in timing_summary.read_text(encoding="utf-8")

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    pinned = scanner.parse_pinned_base_images(dockerfile)
    assert {f"{p.image}:{p.tag}" for p in pinned} == {
        "node:24-bookworm-slim",
        "python:3.11-slim-bookworm",
        "postgres:16-bookworm",
    }

    ok_warns, ok_md = scanner.check_base_currency(
        dockerfile,
        fetch_digest=lambda repo, tag: next(p.digest for p in pinned if p.docker_hub_repo == repo and p.tag == tag),
    )
    assert ok_warns == []
    assert "WARNING" not in ok_md

    moved_warns, moved_md = scanner.check_base_currency(
        dockerfile,
        fetch_digest=lambda repo, tag: "sha256:" + "f" * 64,
    )
    assert len(moved_warns) == len(pinned)
    assert "> [!WARNING]" in moved_md


def test_dockerfile_static_invariants_and_dependency_freeze() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    from_lines = [line.strip() for line in text.splitlines() if re.match(r"^\s*FROM\s+", line)]
    assert from_lines, "Dockerfile has no FROM lines"
    for line in from_lines:
        if re.match(r"^FROM\s+scratch\b", line):
            continue
        assert re.search(r"@sha256:[0-9a-f]{64}\b", line), f"unpinned base image: {line}"

    assert re.search(r"^USER\s+10001:10001\s*$", text, re.MULTILINE), "Dockerfile must set non-root USER 10001:10001"
    assert not re.search(r"^\s*HEALTHCHECK\b", text, re.MULTILINE), "HEALTHCHECK belongs in PR 2, not PR 1"
    assert "--mount=type=secret" in text, "Dockerfile must document BuildKit secret mounts for future secrets"
    assert 'ENTRYPOINT ["/usr/local/bin/looper-container-entrypoint"]' in text
    assert 'CMD ["serve", "--runtime-root", "/var/lib/looper"]' in text
    assert "/usr/share/looper/requirements.resolved.txt" in text

    # Every Python dependency resolver call must pass --exclude-newer with DEPS_EXCLUDE_NEWER.
    logical = _dockerfile_logical_lines(text)
    resolver_runs = 0
    for line in logical:
        if not line.startswith("RUN "):
            continue
        for match in re.finditer(r"\buv\s+(?:pip\s+install|build)\b[^&|;]*", line):
            resolver_runs += 1
            segment = match.group(0)
            assert "--exclude-newer" in segment and "DEPS_EXCLUDE_NEWER" in segment, (
                f"resolver call missing --exclude-newer DEPS_EXCLUDE_NEWER: {segment}"
            )
        # Disallow unpinned pip install calls that resolve dependencies.
        for match in re.finditer(r"(?<!uv\s)\bpip\s+install\b[^&|;]*", line):
            segment = match.group(0)
            assert "--no-deps" in segment or re.search(r"\buv==[0-9]+\.[0-9]+\.[0-9]+\b", segment), (
                f"unfrozen pip install resolver call found: {segment}"
            )
    assert resolver_runs >= 2, f"expected uv build and uv pip install resolver calls, found {resolver_runs}"


def test_dockerignore_allowlist_excludes_nested_secrets_and_includes_copy_sources(tmp_path: Path) -> None:
    ignore_text = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    rules = _parse_dockerignore(ignore_text)
    assert rules and not rules[0][0] and rules[0][1] == "*", ".dockerignore must start with '*' deny-by-default"

    # Extract every build-context COPY source and bind-mount source from Dockerfile.
    dockerfile_text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    copy_sources: list[str] = []
    for line in _dockerfile_logical_lines(dockerfile_text):
        if line.startswith("COPY ") and "--from=" not in line:
            tokens = [tok for tok in line.split()[1:] if not tok.startswith("--")]
            copy_sources.extend(tokens[:-1])  # all tokens except destination
        for m in re.finditer(r"--mount=([^\s]+)", line):
            opts = dict(part.split("=", 1) for part in m.group(1).split(",") if "=" in part)
            if opts.get("type") == "bind" and "from" not in opts and "source" in opts:
                copy_sources.append(opts["source"])
    assert copy_sources, "no build-context COPY/bind sources found in Dockerfile"

    # Plant a fake tree with both required build inputs and nested secrets/state/caches.
    must_include = [
        "pyproject.toml",
        "setup.py",
        "README.md",
        "LICENSE",
        "NOTICE",
        "LICENSE-MIT",
        "scripts/stage-dashboard.sh",
        "looper/cli.py",
        "looper/components.py",
        "looper/components.toml",
        "looper/agents/skill_secrets.py",
        "looper/db/schema.sql",
        "runners/common/index.ts",
        "web/package.json",
        "web/package-lock.json",
        "web/src/App.tsx",
        "web/.gitignore",
    ]
    for src in copy_sources:
        if (ROOT / src).is_file() and src not in must_include:
            must_include.append(src)

    nested_secret_suffixes = [
        ".git",
        ".git/HEAD",
        ".env",
        ".env.local",
        "cert.pem",
        "private.key",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "id_ed25519.pub",
        "credentials.json",
        "operator-token",
        "sign-in-credentials",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "node_modules/pkg/index.js",
        ".looper/state.json",
        ".local/share/data",
        ".venv/bin/python",
        "__pycache__/mod.pyc",
        "local.db",
        "test.sqlite3",
    ]
    must_exclude = [
        "uv.lock",
        "web/dist/index.html",
        "looper/web/dashboard/index.html",
        "looper/.runtime-fingerprint",
        "tests/test_docker_image.py",
        "docs/design.md",
        "scripts/ci/check_docker_image.py",
        "runtime/state.db",
    ]
    for prefix in ("", "looper/", "looper/sub/", "runners/sub/", "web/sub/"):
        for suffix in nested_secret_suffixes:
            must_exclude.append(f"{prefix}{suffix}")

    for rel in must_include:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ok\n", encoding="utf-8")
        assert not _dockerignore_excludes(rules, rel), f"required build input excluded by .dockerignore: {rel}"

    for rel in must_exclude:
        # Plant only file-like paths (skip planting both '.git' file and '.git/HEAD' on disk).
        if not rel.endswith("/.git") and rel != ".git":
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("secret\n", encoding="utf-8")
        assert _dockerignore_excludes(rules, rel), f"sensitive/local path NOT excluded by .dockerignore: {rel}"

    # Verify every Dockerfile COPY/bind source itself is included.
    for src in copy_sources:
        assert not _dockerignore_excludes(rules, src), f"Dockerfile source excluded by .dockerignore: {src}"


def test_docker_workflow_invariants_and_trigger_coverage() -> None:
    wf_text = (ROOT / ".github/workflows/docker-tests.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(wf_text)
    assert doc["permissions"] == {"contents": "read"}
    assert "secrets." not in wf_text
    assert "docker/login-action" not in wf_text
    for job in doc["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"

    # Workflow must compute commit timestamp and pass DEPS_EXCLUDE_NEWER + check requirements.resolved.txt.
    assert "git log -1 --format=%cI" in wf_text
    assert wf_text.count("DEPS_EXCLUDE_NEWER=") >= 5, "every wheel/runtime build must receive DEPS_EXCLUDE_NEWER"
    assert "/usr/share/looper/requirements.resolved.txt" in wf_text

    # Pull-request path filter must be a superset of the .dockerignore allow-list.
    on_block = doc.get("on") or doc.get(True)  # PyYAML parses bare `on:` as boolean True
    wf_paths = set(on_block["pull_request"]["paths"])
    wf_regexes = [_docker_pattern_to_regex(p) for p in wf_paths]

    for required_meta in ("Dockerfile", ".dockerignore", ".github/workflows/docker-tests.yml", "scripts/ci/check_docker_image.py"):
        assert required_meta in wf_paths, f"workflow paths missing {required_meta}"

    rules = _parse_dockerignore((ROOT / ".dockerignore").read_text(encoding="utf-8"))
    allow_entries = [raw for is_neg, raw, _rx in rules if is_neg]
    assert allow_entries, ".dockerignore must contain allow-list '!' entries"
    for entry in allow_entries:
        is_dir = entry.endswith("/") or (ROOT / entry).is_dir()
        if is_dir:
            expected_glob = f"{entry.rstrip('/')}/**"
            assert expected_glob in wf_paths, f"workflow paths missing directory trigger {expected_glob} for .dockerignore '!{entry}'"
            sample = f"{entry.rstrip('/')}/nested/file.txt"
        else:
            sample = entry
        assert any(rx.match(sample) for rx in wf_regexes), (
            f"workflow paths {sorted(wf_paths)} do not cover .dockerignore allow-list entry '!{entry}'"
        )
    assert _dockerignore_excludes(rules, "docker/secrets/postgres_admin_password")
    assert _dockerignore_excludes(rules, "docker/compose/start.py")


_UNBUNDLED_MARKERS = (
    "downloads.claude.ai",
    "claude-code-releases",
    "claude.ai/install.sh",
    "antigravity.google",
    "agy_cli_linux",
    "google-antigravity/antigravity-cli",
    "@anthropic-ai/claude-code",
    "storage.googleapis.com/claude-code-dist",
)


def test_published_dsh_package_examples_are_not_scanned_as_secrets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    payload = b"https://deploy:s3cr3tp4ss@registry.example.com/simple\n/home/runner/work/looper\n"
    packaged = _make_oci_tar(tmp_path / "dsh.oci.tar", layers=[
        *_clean_layers(),
        ("COPY dsh /opt/looper-dsh", {
            "opt/looper-dsh/lib/node_modules/zod/string.test.ts": payload,
        }),
    ])
    assert scanner.main(["scan-secrets-paths", str(packaged)]) == 0

    both = _make_oci_tar(tmp_path / "both.oci.tar", layers=[
        *_clean_layers(),
        ("COPY dsh /opt/looper-dsh", {
            "opt/looper-dsh/lib/node_modules/zod/string.test.ts": payload,
            "var/lib/looper/leaked.txt": payload,
        }),
    ])
    assert scanner.main(["scan-secrets-paths", str(both)]) == 1
    err = capsys.readouterr().err
    assert "leaked.txt" in err
    assert "string.test.ts" not in err


def test_dockerfile_run_lines_do_not_download_unbundled_clis() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for line in _dockerfile_logical_lines(text):
        if not line.startswith("RUN "):
            continue
        for marker in _UNBUNDLED_MARKERS:
            assert marker not in line, line


def test_unbundled_agent_cli_scan_rejects_binaries_and_history(tmp_path: Path) -> None:
    clean = _make_oci_tar(tmp_path / "clean.oci.tar", layers=_clean_layers())
    assert scanner.scan_unbundled_agent_clis(scanner.load_oci_tar(clean)) == []
    assert scanner.main(["scan-unbundled-agent-clis", str(clean)]) == 0

    named_like_source = _make_oci_tar(tmp_path / "source.oci.tar", layers=[
        *_clean_layers(),
        ("COPY claude_code.py /usr/local/lib/claude_code.py", {
            "usr/local/lib/claude_code.py": b"print('ok')\n",
            "usr/share/looper/agent-clis.json": b"https://downloads.claude.ai/claude-code-releases/x\n",
        }),
    ])
    assert scanner.scan_unbundled_agent_clis(scanner.load_oci_tar(named_like_source)) == []

    binary = _make_oci_tar(tmp_path / "binary.oci.tar", layers=[
        *_clean_layers(),
        ("COPY claude /usr/local/bin/claude", {"usr/local/bin/claude": b"#!/bin/sh\n"}),
    ])
    binary_findings = scanner.scan_unbundled_agent_clis(scanner.load_oci_tar(binary))
    assert any(item.rule == "unbundled_cli_binary" and item.detail == "claude" for item in binary_findings)
    assert scanner.main(["scan-unbundled-agent-clis", str(binary)]) == 1

    history = _make_oci_tar(
        tmp_path / "history.oci.tar",
        layers=_clean_layers(),
        extra_history=["RUN curl -fsSL https://downloads.claude.ai/claude-code-releases/1/linux-x64/claude -o /tmp/claude"],
    )
    history_findings = scanner.scan_unbundled_agent_clis(scanner.load_oci_tar(history))
    assert any(item.rule == "unbundled_cli_download" for item in history_findings)
