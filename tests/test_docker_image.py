"""Tests for the Docker image scanner, base-image currency check, Dockerfile, and .dockerignore."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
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
    extra_history: list[str] | None = None,
    nested_index: bool = False,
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
    for cmd in extra_history or []:
        history.append({"created_by": cmd, "empty_layer": True})

    config_doc = {
        "architecture": "amd64",
        "os": "linux",
        "config": {
            "Env": env if env is not None else ["PATH=/usr/local/bin:/usr/bin:/bin", "TZ=UTC"],
            "Labels": labels if labels is not None else {"org.opencontainers.image.source": "https://github.com/foolzzz/looper"},
            "Entrypoint": ["looper"],
            "Cmd": ["serve", "--runtime-root", "/var/lib/looper"],
            "User": "10001:10001",
        },
        "history": history,
    }
    cfg_digest, cfg_size = put_blob(json.dumps(config_doc).encode("utf-8"))
    manifest_doc = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json",
            "digest": cfg_digest,
            "size": cfg_size,
        },
        "layers": manifest_layers,
    }
    man_digest, man_size = put_blob(json.dumps(manifest_doc).encode("utf-8"))

    if nested_index:
        att_digest, att_size = put_blob(b"{}")
        outer_index = {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": att_digest,
                    "size": att_size,
                    "platform": {"os": "unknown", "architecture": "unknown"},
                    "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": man_digest,
                    "size": man_size,
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
            ],
        }
        idx_digest, idx_size = put_blob(json.dumps(outer_index).encode("utf-8"))
        root_index = {
            "schemaVersion": 2,
            "manifests": [{
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "digest": idx_digest,
                "size": idx_size,
            }],
        }
    else:
        root_index = {
            "schemaVersion": 2,
            "manifests": [{
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": man_digest,
                "size": man_size,
            }],
        }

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


def test_clean_oci_image_passes_both_scans_and_reports_size(tmp_path: Path) -> None:
    oci = _make_oci_tar(tmp_path / "clean.oci.tar", layers=_clean_layers(), nested_index=True)
    summary = tmp_path / "summary.md"

    assert scanner.main(["scan-secrets-paths", str(oci)]) == 0
    assert scanner.main(["scan-git-and-creds", str(oci)]) == 0
    assert scanner.main(["report-size", str(oci), "--summary-file", str(summary)]) == 0

    text = summary.read_text(encoding="utf-8")
    assert "### Image Size (amd64, decimal MB)" in text
    assert "| **Total** |" in text


@pytest.mark.parametrize("rule,payload", [
    ("github_token", "token = ghp_" + "A1b2C3d4E5" * 4),
    ("api_key_sk", "key = sk-" + "abcdef1234567890ABCD"),
    ("aws_access_key", "aws = AKIA" + "0123456789ABCDEF"),
    ("pem_private_key", "-----BEGIN RSA PRIVATE KEY-----\nabc\n"),
    ("credential_url", "https://deploy:s3cr3tp4ss@registry.example.com/simple"),
    ("local_path_macos", "/Users/developer/work/looper"),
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
    ("label", {"labels": {"org.example.build_dir": "/Users/dev/src/looper"}}, "local_path_macos"),
    ("history", {"extra_history": ["RUN echo /home/ci-runner/workspace"]}, "local_path_linux_home"),
])
def test_secrets_and_paths_positive_controls_fire_in_metadata(
    tmp_path: Path, where: str, kwargs: dict, expected_rule: str,
) -> None:
    oci = _make_oci_tar(tmp_path / f"{where}.oci.tar", layers=_clean_layers(), **kwargs)
    findings = scanner.scan_secrets_and_paths(scanner.load_oci_tar(oci))
    assert any(f.rule == expected_rule for f in findings), findings


@pytest.mark.parametrize("name,layers,kwargs,expected_rule", [
    ("git_dir", [("ADD base", {"src/.git/HEAD": b"ref: refs/heads/main\n"})], {}, "git_metadata_in_image"),
    ("git_file", [("COPY . /app", {"app/.git": b"gitdir: /work/.git/worktrees/x\n"})], {}, "git_metadata_in_image"),
    ("leftover_whl", [("RUN pip", {"tmp/looper-2.15.62-py3-none-any.whl": b"PK"})], {}, "wheel_left_in_image"),
    ("pip_cache", [("RUN pip", {"root/.cache/pip/http/x": b"x"})], {}, "build_cache_in_image"),
    ("npm_cache", [("RUN npm", {"root/.npm/_cacache/x": b"x"})], {}, "build_cache_in_image"),
    ("github_token_env", _clean_layers(), {"env": ["GITHUB_TOKEN=abc"]}, "github_token_var"),
    ("actions_env", _clean_layers(), {"env": ["ACTIONS_RUNTIME_TOKEN=abc"]}, "actions_runtime_var"),
    ("npm_token_history", _clean_layers(), {"extra_history": ["ARG NPM_TOKEN"]}, "npm_token_var"),
    ("pip_index_history", _clean_layers(), {"extra_history": ["ENV PIP_INDEX_URL=https://u:p@pypi.invalid/simple"]}, "pip_index_cred_var"),
])
def test_git_and_build_credentials_positive_controls_fire(
    tmp_path: Path, name: str, layers: list[tuple[str, dict[str, bytes]]], kwargs: dict, expected_rule: str,
) -> None:
    oci = _make_oci_tar(tmp_path / f"{name}.oci.tar", layers=layers, **kwargs)
    findings = scanner.scan_git_and_credentials(scanner.load_oci_tar(oci))
    assert any(f.rule == expected_rule for f in findings), findings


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

    # Matching digests produce no warning; a moved digest warns without failing.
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


def test_dockerfile_static_invariants() -> None:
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
    assert 'ENTRYPOINT ["looper"]' in text
    assert 'CMD ["serve", "--runtime-root", "/var/lib/looper"]' in text


def test_dockerignore_excludes_sensitive_and_local_paths() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    required_patterns = {
        ".env", ".env.*", "*.pem", "*.key", "credentials.json", "operator-token", "sign-in-credentials",
        ".git", ".looper", ".local", ".venv", "runtime",
        "node_modules", "dist", "build", "web/dist", "looper/web/dashboard", "uv.lock",
        "*.db", "*.sqlite", "*.sqlite3",
    }
    missing = required_patterns - set(lines)
    assert not missing, f".dockerignore is missing required exclusions: {sorted(missing)}"

    # Ensure build inputs are never accidentally shadowed by overly broad globs.
    for needed in (
        "pyproject.toml",
        "setup.py",
        "scripts/stage-dashboard.sh",
        "looper/agents/skill_secrets.py",
        "looper/db/schema.sql",
        "web/package-lock.json",
    ):
        assert needed not in lines and Path(needed).name not in lines


def test_docker_workflow_is_read_only_and_passes_no_secret_build_args() -> None:
    wf_text = (ROOT / ".github/workflows/docker-tests.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(wf_text)
    assert doc["permissions"] == {"contents": "read"}
    assert "secrets." not in wf_text
    assert "docker/login-action" not in wf_text
    for job in doc["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"
