"""GHCR release selection, the bootstrap guard, and the workflow permission gates."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
BASELINE_PATH = ROOT / "scripts" / "release" / "first_image_baseline.json"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"

# The three ecosystems that were already in the file. The docker entry is the
# only addition, and it is the only one allowed a non-zero pull-request limit.
DEPENDABOT_PREFIX = """\
version: 2

updates:
  - package-ecosystem: pip
    directories:
      - "/"
    schedule:
      interval: weekly
    open-pull-requests-limit: 0
    groups:
      python-security:
        applies-to: security-updates
        patterns:
          - "*"

  - package-ecosystem: npm
    directory: "/web"
    schedule:
      interval: weekly
    open-pull-requests-limit: 0
    groups:
      dashboard-security:
        applies-to: security-updates
        patterns:
          - "*"

  - package-ecosystem: github-actions
    directory: "/"
    schedule:
      interval: weekly
    open-pull-requests-limit: 0
    groups:
      actions-security:
        applies-to: security-updates
        patterns:
          - "*"
"""

LATEST_RE = re.compile(r"(?<![\w-])latest(?![\w-])|:latest\b|--latest\b")
DIGEST_A = "sha256:" + ("ab" * 32)
DIGEST_B = "sha256:" + ("cd" * 32)
DIGEST_C = "sha256:" + ("ef" * 32)
INDEX_MEDIA = "application/vnd.oci.image.index.v1+json"
MANIFEST_MEDIA = "application/vnd.oci.image.manifest.v1+json"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


image_release = _load("image_release", ROOT / "scripts" / "release" / "image_release.py")


def _baseline():
    return image_release.load_baseline(BASELINE_PATH)


def _state(
    tags: list[tuple[str, str]] | None = None,
    releases: list[tuple[tuple[int, int, int], bool, bool]] | None = None,
    *,
    visibility: str | None = "public",
    repository: str | None = "foolzzz/looper",
    package_missing: bool = False,
    error_kind: str | None = None,
    error_message: str = "",
):
    return image_release.RegistryState(
        tags=tuple(image_release.ImageTag(name, digest) for name, digest in tags or []),
        releases=tuple(
            image_release.PublishedRelease(version, draft, prerelease)
            for version, draft, prerelease in releases or []
        ),
        visibility=visibility,
        repository=repository,
        package_missing=package_missing,
        error_kind=error_kind,
        error_message=error_message,
    )


def _select(candidate: str, state, source: str | None = None):
    version = image_release.parse_version(candidate)
    return image_release.select_predecessor(
        candidate=candidate,
        state=state,
        baseline_source=source or image_release.baseline_source_for(version),
        baseline=_baseline(),
    )


class ScriptedTransport(image_release.Transport):
    def __init__(self, responder) -> None:
        self.calls: list[tuple[str, str, dict[str, str]]] = []
        self._responder = responder

    def send(self, method: str, url: str, headers, body: bytes | None = None) -> image_release.HttpResult:
        stored = {key.lower(): value for key, value in dict(headers).items()}
        self.calls.append((method, url, stored))
        return self._responder(method, url, stored)


def _http(status: int, body: object, headers: dict[str, str] | None = None) -> image_release.HttpResult:
    payload = body if isinstance(body, bytes) else json.dumps(body).encode()
    return image_release.HttpResult(status, {key.lower(): value for key, value in (headers or {}).items()}, payload)


def _digest(body: bytes) -> str:
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _manifest() -> tuple[bytes, str]:
    body = json.dumps(
        {"schemaVersion": 2, "mediaType": MANIFEST_MEDIA, "layers": []},
        separators=(",", ":"),
    ).encode()
    return body, _digest(body)


def _index(manifests: list[dict]) -> tuple[bytes, str]:
    body = json.dumps(
        {"schemaVersion": 2, "mediaType": INDEX_MEDIA, "manifests": manifests},
        separators=(",", ":"),
    ).encode()
    return body, _digest(body)


def _platform(digest: str, architecture: str, *, attestation: bool = False, subject: str | None = None) -> dict:
    item = {
        "mediaType": MANIFEST_MEDIA,
        "digest": digest,
        "size": 2,
        "platform": {
            "os": "unknown" if attestation else "linux",
            "architecture": "unknown" if attestation else architecture,
        },
    }
    if attestation:
        item["annotations"] = {
            "vnd.docker.reference.type": "attestation-manifest",
            "vnd.docker.reference.digest": subject or digest,
        }
    return item


def _workflow(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(doc: dict) -> dict:
    raw = doc.get(True, doc.get("on"))
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        return {raw: {}}
    if isinstance(raw, list):
        return {item: {} for item in raw}
    return {}


def _grants_packages_write(permissions) -> bool:
    if permissions is None:
        return False
    if isinstance(permissions, str):
        return permissions == "write-all"
    if isinstance(permissions, dict):
        return permissions.get("packages") == "write"
    return False


def _effective_permissions(doc: dict, job: dict):
    if "permissions" in job:
        return job["permissions"]
    return doc.get("permissions")


def _push_is_tags_only(push) -> bool:
    if not isinstance(push, dict) or "branches" in push or "branches-ignore" in push:
        return False
    tags = push.get("tags")
    return isinstance(tags, list) and bool(tags)


def _guard(**overrides: str) -> None:
    values = {
        "event_name": "workflow_dispatch",
        "ref": "refs/heads/main",
        "repository": "foolzzz/looper",
        "expected_sha": "a" * 40,
        "github_sha": "a" * 40,
        "confirm": "true",
        "default_branch": "main",
        "fork": "false",
    }
    values.update(overrides)
    image_release.evaluate_bootstrap(**values)


def test_ubuntu_latest_is_not_the_mutable_tag() -> None:
    assert LATEST_RE.search("runs-on: ubuntu-latest") is None
    assert LATEST_RE.search("decide-latest") is None
    assert LATEST_RE.search("ghcr.io/foolzzz/looper:latest")
    assert LATEST_RE.search("--latest=false")
    assert LATEST_RE.search("the latest tag")


def test_locked_wheel_baseline_matches_the_published_asset() -> None:
    baseline = _baseline()
    assert baseline.first_image_version == (2, 15, 66)
    assert baseline.wheel_version == (2, 15, 64)
    assert baseline.sha256 == "772368367ac0cafeb183b41931cafe6dc9705ad8cf1a0cf328195e60f0170412"
    assert baseline.url.endswith("/v2.15.64/looper-2.15.64-py3-none-any.whl")
    chosen = _select(
        "2.15.66",
        _state(releases=[((2, 15, 63), False, False), ((2, 15, 64), False, False)]),
    )
    assert chosen.source == "wheel"
    assert chosen.wheel_version == "2.15.64"
    assert chosen.wheel_sha256 == baseline.sha256


def test_versions_before_the_first_image_stay_wheel_only() -> None:
    assert image_release.image_release_enabled((2, 15, 63)) is False
    assert image_release.image_release_enabled((2, 15, 64)) is False
    assert image_release.image_release_enabled((2, 15, 65)) is False
    assert image_release.image_release_enabled((2, 15, 66)) is True
    assert image_release.baseline_source_for((2, 15, 63)) == "none"
    assert image_release.baseline_source_for((2, 15, 64)) == "none"
    assert image_release.baseline_source_for((2, 15, 65)) == "none"
    assert image_release.baseline_source_for((2, 15, 66)) == "wheel"
    assert image_release.baseline_source_for((2, 15, 67)) == "ghcr"
    chosen = _select("2.15.64", _state(tags=[("v2.15.63", DIGEST_A)], releases=[((2, 15, 63), False, False)]))
    assert chosen.source == "none"


def test_v2_15_65_is_wheel_only_and_v2_15_66_is_an_image_release() -> None:
    """Tags below v2.15.66 stay wheel-only, including a workflow_dispatch rerun of v2.15.65."""
    assert image_release.image_release_enabled((2, 15, 65)) is False
    assert image_release.baseline_source_for((2, 15, 65)) == "none"
    assert image_release.release_note_errors("docker pull ghcr.io/foolzzz/looper:v2.15.65", "2.15.65") == []
    chosen = _select(
        "2.15.65",
        _state(tags=[("v2.15.64", DIGEST_A)], releases=[((2, 15, 64), False, False)]),
    )
    assert chosen.source == "none"
    assert image_release.image_release_enabled((2, 15, 66)) is True
    assert image_release.baseline_source_for((2, 15, 66)) == "wheel"
    doc = _workflow(WORKFLOWS / "release.yml")
    assert "workflow_dispatch" in _triggers(doc)
    assert "needs.classify.outputs.image_release == 'false'" in doc["jobs"]["release"]["if"]
    assert "image_release == 'true'" in doc["jobs"]["image"]["if"]
    classify_run = "\n".join(str(step.get("run", "")) for step in doc["jobs"]["classify"]["steps"])
    assert "classify-version" in classify_run


def test_wheel_job_runs_only_for_an_explicit_false_classification(tmp_path: Path) -> None:
    """A missing or invalid image_release value must fail before a publishing job."""
    doc = _workflow(WORKFLOWS / "release.yml")
    release_if = str(doc["jobs"]["release"]["if"])
    assert "needs.classify.outputs.image_release == 'false'" in release_if
    assert "image_release != 'true'" not in release_if
    assert _needs(doc["jobs"]["release"]) == {"classify"}
    for name in ("image", "publish", "promote"):
        assert "needs.classify.outputs.image_release == 'true'" in str(doc["jobs"][name]["if"])
        assert "classify" in _needs(doc["jobs"][name])
    guard = next(
        step
        for step in doc["jobs"]["classify"]["steps"]
        if step.get("name") == "Reject a missing or invalid image_release value"
    )
    assert guard["env"]["IMAGE_RELEASE"] == "${{ steps.classify.outputs.image_release }}"
    script = str(guard["run"])
    assert "before any publishing job" in script
    for value, code in (
        ("", 1),
        ("yes", 1),
        ("TRUE", 1),
        ("true ", 1),
        ("falsey", 1),
        ("true", 0),
        ("false", 0),
    ):
        completed = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": os.environ["PATH"], "IMAGE_RELEASE": value},
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == code, (value, completed.stdout, completed.stderr)
        if code == 1:
            assert "missing or invalid" in completed.stdout
    script_path = ROOT / "scripts" / "release" / "image_release.py"
    for tag, version, expected in (
        ("v2.15.65", "2.15.65", "false"),
        ("v2.15.66", "2.15.66", "true"),
    ):
        output = tmp_path / f"classify-{version}.txt"
        completed = subprocess.run(
            [
                sys.executable,
                str(script_path),
                "classify-version",
                "--tag",
                tag,
                "--github-output",
                str(output),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert output.read_text(encoding="utf-8") == f"version={version}\nimage_release={expected}\n"
        assert completed.stdout == f"version {version} image_release={expected}\n"


def test_counterexample_formal_predecessor_rejects_a_wheel_baseline() -> None:
    state = _state(
        tags=[("v2.15.63", DIGEST_A), ("latest", DIGEST_A)],
        releases=[((2, 15, 62), False, False), ((2, 15, 63), False, False)],
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.66", state, "wheel")
    assert caught.value.kind == "predecessor"
    assert "baseline source is still the wheel" in str(caught.value)


def test_counterexample_bootstrap_tag_is_not_the_first_image_predecessor() -> None:
    assert image_release.excludes_bootstrap("bootstrap-1001") is True
    assert image_release.accepted_predecessor_version("bootstrap-v2.15.63", (2, 15, 66)) is None
    state = _state(
        tags=[
            ("bootstrap-1001", DIGEST_A),
            ("bootstrap-v2.15.63", DIGEST_B),
            ("latest", DIGEST_A),
            ("v2.15.66", DIGEST_C),
        ],
        releases=[
            ((2, 15, 62), False, False),
            ((2, 15, 64), True, False),
            ((2, 15, 64), False, True),
            ((2, 15, 64), False, False),
        ],
    )
    chosen = _select("2.15.66", state)
    assert chosen.source == "wheel"
    assert chosen.wheel_version == "2.15.64"
    assert chosen.wheel_sha256 == _baseline().sha256


def test_a_newer_public_release_below_the_first_image_rejects_the_locked_wheel() -> None:
    state = _state(releases=[((2, 15, 62), False, False), ((2, 15, 63), False, False)])
    stale = image_release.Baseline(
        (2, 15, 66),
        (2, 15, 62),
        "https://github.com/foolzzz/looper/releases/download/v2.15.62/looper-2.15.62-py3-none-any.whl",
        "19f833aa7b73687c2d0ac317cc7be3db069f85043e2575f7fc1bf09473c64d90",
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.select_predecessor(
            candidate="2.15.66",
            state=state,
            baseline_source="wheel",
            baseline=stale,
        )
    assert caught.value.kind == "predecessor"
    assert "2.15.63" in str(caught.value)
    assert "re-lock" in str(caught.value).lower()


def test_public_v2_15_64_rejects_the_locked_v2_15_63_baseline() -> None:
    """First image 2.15.66 with the locked 2.15.63 wheel fails once 2.15.64 is public."""
    state = _state(
        releases=[
            ((2, 15, 63), False, False),
            ((2, 15, 64), False, False),
        ]
    )
    stale = image_release.Baseline(
        (2, 15, 66),
        (2, 15, 63),
        "https://github.com/foolzzz/looper/releases/download/v2.15.63/looper-2.15.63-py3-none-any.whl",
        "298f05eb4557ace19ead5b8eb3a9e45986d24e185356548149e419ecea0e7be1",
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.select_predecessor(
            candidate="2.15.66", state=state, baseline_source="wheel", baseline=stale,
        )
    message = str(caught.value)
    assert caught.value.kind == "predecessor"
    assert "2.15.63" in message
    assert "2.15.64" in message
    assert "re-lock" in message.lower()
    assert "first_image_baseline.json" in message


def test_public_v2_15_65_rejects_the_locked_v2_15_64_baseline() -> None:
    state = _state(releases=[((2, 15, 64), False, False), ((2, 15, 65), False, False)])
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.66", state)
    assert caught.value.kind == "predecessor"
    assert (
        "locked wheel baseline is 2.15.64 but the previous public release is "
        "2.15.65. Re-lock scripts/release/first_image_baseline.json"
    ) in str(caught.value)


def test_counterexample_predecessor_query_failure_blocks() -> None:
    for kind in ("query", "permission", "network", "auth"):
        state = _state(error_kind=kind, error_message=f"{kind} failed", visibility=None)
        for candidate in ("2.15.65", "2.15.66"):
            with pytest.raises(image_release.ReleaseFailure) as caught:
                _select(candidate, state)
            assert caught.value.kind == kind


def test_later_image_releases_use_the_previous_formal_digest() -> None:
    state = _state(
        tags=[
            ("v2.15.66", DIGEST_A),
            ("bootstrap-9", DIGEST_B),
            ("latest", DIGEST_A),
            ("v2.15.67", DIGEST_C),
        ],
        releases=[((2, 15, 63), False, False), ((2, 15, 66), False, False)],
    )
    chosen = _select("2.15.67", state)
    assert chosen.source == "ghcr"
    assert chosen.digest == DIGEST_A
    assert chosen.wheel_version == "2.15.66"
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.67", state, "wheel")
    assert caught.value.kind == "predecessor"


def test_counterexample_wheel_era_ghcr_tag_is_not_a_later_predecessor() -> None:
    """Candidate 2.15.67 with only a stray v2.15.64 GHCR tag must fail."""
    state = _state(
        tags=[("v2.15.64", DIGEST_A), ("latest", DIGEST_A)],
        releases=[((2, 15, 64), False, False)],
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.67", state)
    assert caught.value.kind == "predecessor"
    assert "2.15.64" not in caught.value.kind
    kept = _state(
        tags=[("v2.15.64", DIGEST_A), ("v2.15.66", DIGEST_B)],
        releases=[((2, 15, 64), False, False), ((2, 15, 66), False, False)],
    )
    chosen = _select("2.15.67", kept)
    assert chosen.source == "ghcr"
    assert chosen.digest == DIGEST_B
    assert chosen.wheel_version == "2.15.66"


def test_a_published_image_release_missing_its_tag_blocks() -> None:
    state = _state(
        tags=[("v2.15.64", DIGEST_A)],
        releases=[((2, 15, 64), False, False), ((2, 15, 66), False, False)],
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.67", state)
    assert "v2.15.66" in str(caught.value)


def test_the_first_image_refuses_a_ghcr_source_when_no_formal_tag_exists() -> None:
    state = _state(tags=[("bootstrap-1", DIGEST_A)], releases=[((2, 15, 62), False, False)])
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.66", state, "ghcr")
    assert "locked wheel baseline" in str(caught.value)


def test_counterexample_latest_never_moves_back() -> None:
    tags = (
        image_release.ImageTag("v2.15.66", DIGEST_A),
        image_release.ImageTag("latest", DIGEST_A),
        image_release.ImageTag("bootstrap-4", DIGEST_B),
    )
    assert image_release.promotion_for((2, 15, 64), tags) == "keep"
    assert image_release.promotion_for((2, 15, 66), tags) == "keep"
    assert image_release.promotion_for((2, 15, 67), tags) == "move"
    unknown = (image_release.ImageTag("latest", DIGEST_B), image_release.ImageTag("v2.15.66", DIGEST_A))
    assert image_release.promotion_for((2, 15, 67), unknown) == "keep"
    assert image_release.promotion_for((2, 15, 64), ()) == "move"


def test_a_candidate_that_is_already_latest_keeps_the_pointer() -> None:
    tags = (
        image_release.ImageTag("v2.15.66", DIGEST_A),
        image_release.ImageTag("latest", DIGEST_A),
    )
    assert image_release.promotion_for((2, 15, 66), tags) == "keep"
    newer = (
        image_release.ImageTag("v2.15.66", DIGEST_A),
        image_release.ImageTag("latest", DIGEST_A),
        image_release.ImageTag("v2.15.67", DIGEST_C),
    )
    assert image_release.promotion_for((2, 15, 67), newer) == "move"


def _accepted_index(amd64: str, arm64: str, *, attest: bool = True) -> dict:
    manifests = [
        _platform(amd64, "amd64"),
        _platform(arm64, "arm64"),
    ]
    if attest:
        manifests.append(_platform(DIGEST_A, "amd64", attestation=True, subject=amd64))
        manifests.append(_platform(DIGEST_B, "arm64", attestation=True, subject=arm64))
    return json.loads(_index(manifests)[0])


def test_rendered_index_matches_the_accepted_digests() -> None:
    manifest = image_release.render_index(
        platforms={
            "linux/amd64": {"digest": DIGEST_A, "size": 2, "mediaType": MANIFEST_MEDIA},
            "linux/arm64": {"digest": DIGEST_C, "size": 2, "mediaType": MANIFEST_MEDIA},
        },
        attestations={
            "linux/amd64": {"digest": DIGEST_B, "size": 2, "mediaType": MANIFEST_MEDIA},
            "linux/arm64": {"digest": DIGEST_B, "size": 2, "mediaType": MANIFEST_MEDIA},
        },
    )
    image_release.bind_accepted_index(
        index=json.loads(manifest),
        accepted={"linux/amd64": DIGEST_A, "linux/arm64": DIGEST_C},
    )


def test_a_platform_digest_that_differs_from_the_accepted_one_blocks_the_version_tag() -> None:
    accepted = {"linux/amd64": DIGEST_A, "linux/arm64": DIGEST_C}
    index = _accepted_index(DIGEST_B, DIGEST_C)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.bind_accepted_index(index=index, accepted=accepted)
    assert caught.value.kind == "digest"
    assert "version tag" in str(caught.value)

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "PUT":
            return _http(201, b"", {"docker-content-digest": DIGEST_A})
        return _http(200, {"token": "registry-token"})

    transport = ScriptedTransport(respond)
    manifest = image_release.render_index(
        platforms={
            "linux/amd64": {"digest": DIGEST_B, "size": 2, "mediaType": MANIFEST_MEDIA},
            "linux/arm64": {"digest": DIGEST_C, "size": 2, "mediaType": MANIFEST_MEDIA},
        },
        attestations={
            "linux/amd64": {"digest": DIGEST_A, "size": 2, "mediaType": MANIFEST_MEDIA},
            "linux/arm64": {"digest": DIGEST_A, "size": 2, "mediaType": MANIFEST_MEDIA},
        },
    )
    with pytest.raises(image_release.ReleaseFailure):
        image_release.publish_verified_index(
            manifest=manifest,
            tag="v2.15.66",
            accepted=accepted,
            transport=transport,
            github_username="release-actor",
            github_token="token",
        )
    assert [call[0] for call in transport.calls] == []


def test_an_index_without_provenance_refuses_the_version_tag() -> None:
    index = _accepted_index(DIGEST_A, DIGEST_C, attest=False)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.bind_accepted_index(
            index=index,
            accepted={"linux/amd64": DIGEST_A, "linux/arm64": DIGEST_C},
        )
    assert "provenance" in str(caught.value)


def test_counterexample_version_tag_pointing_elsewhere_is_refused() -> None:
    assert image_release.tag_plan(existing_digest=None, built_digest=DIGEST_A) == "create"
    assert image_release.tag_plan(existing_digest=DIGEST_A, built_digest=DIGEST_A) == "reuse"
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.tag_plan(existing_digest=DIGEST_A, built_digest=DIGEST_B)
    assert caught.value.kind == "digest"
    assert "another digest" in str(caught.value)


def test_a_visibility_gate_rerun_reuses_the_recorded_digest_without_building() -> None:
    plan = image_release.publication_plan(existing_digest=DIGEST_A, recorded_digest=DIGEST_A)
    assert plan.action == "reuse"
    assert plan.digest == DIGEST_A
    missing_tag = image_release.publication_plan(existing_digest=None, recorded_digest=DIGEST_A)
    assert missing_tag.action == "reattach"
    assert missing_tag.digest == DIGEST_A
    first = image_release.publication_plan(existing_digest="", recorded_digest="")
    assert first.action == "build"
    assert first.digest == ""


def _publication_zip(digest: str, **fields: object) -> bytes:
    buffer = io.BytesIO()
    payload: dict[str, object] = {
        "index": digest,
        "revision": _REVISION,
        "ref": "refs/tags/v2.15.64",
        "execution_ref": "refs/tags/v2.15.64",
        "execution_sha": _REVISION,
        "event": "push",
        "workflow": ".github/workflows/release.yml",
    }
    for key, value in fields.items():
        if value is None:
            payload.pop(key, None)
        else:
            payload[key] = value
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("publication.json", json.dumps(payload))
    return buffer.getvalue()


_REVISION = "a" * 40


def _record_source(**overrides: object) -> image_release.RecordSource:
    values: dict[str, object] = {
        "workflow": ".github/workflows/release.yml",
        "events": ["push", "workflow_dispatch"],
        "ref": "refs/tags/v2.15.64",
        "revision": _REVISION,
    }
    values.update(overrides)
    return image_release.record_source(
        workflow=str(values["workflow"]),
        events=list(values["events"]),  # type: ignore[arg-type]
        ref=str(values["ref"]),
        revision=str(values["revision"]),
    )


def _artifact(artifact_id: int, name: str, *, expired: bool = False, created_at: str = "2026-12-06T00:00:00Z", run_id: int = 9) -> dict:
    return {
        "id": artifact_id,
        "name": name,
        "expired": expired,
        "created_at": created_at,
        "workflow_run": {"id": run_id, "head_sha": _REVISION, "head_branch": "v2.15.64"},
    }


def _run_payload(**overrides: object) -> dict:
    payload: dict[str, object] = {
        "path": ".github/workflows/release.yml",
        "event": "push",
        "head_sha": _REVISION,
        "head_branch": "v2.15.64",
    }
    payload.update(overrides)
    return payload


class _CommitMap(image_release.Transport):
    """Answer full-ref commit lookups and delegate every other request."""

    def __init__(self, inner: image_release.Transport, refs: dict[str, str | None]) -> None:
        self.inner = inner
        self.refs = refs

    def send(self, method: str, url: str, headers, body: bytes | None = None) -> image_release.HttpResult:
        marker = "/repos/foolzzz/looper/commits/"
        if marker in url:
            ref = unquote(url.split(marker, 1)[1])
            sha = self.refs.get(ref)
            if sha is None:
                return _http(404, {"message": "Not Found"})
            return _http(200, {"sha": sha})
        return self.inner.send(method, url, headers, body)


def _fetch(
    transport: ScriptedTransport,
    tmp_path: Path,
    name: str = "looper-image-digest-v2.15.64",
    refs: dict[str, str | None] | None = None,
    **source: object,
):
    mapped: dict[str, str | None] = {
        "refs/tags/v2.15.64": _REVISION,
        "refs/tags/v2.15.65": _REVISION,
    }
    if refs:
        mapped.update(refs)
    return image_release.fetch_recorded_publication(
        _CommitMap(transport, mapped),
        "token",
        name,
        tmp_path / "publication.json",
        _record_source(**source),
    )


def test_a_missing_digest_artifact_is_empty_and_a_permission_error_is_not(tmp_path: Path) -> None:
    def empty(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        assert url.endswith("/actions/artifacts?name=looper-image-digest-v2.15.64&per_page=100")
        return _http(200, {"artifacts": []})

    output = tmp_path / "publication.json"
    found = _fetch(ScriptedTransport(empty), tmp_path)
    assert found.outcome == "missing"
    assert found.digest == ""
    assert not output.exists()

    def denied(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        return _http(403, {"message": "no"})

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(denied), tmp_path)
    assert caught.value.kind == "permission"


def test_an_expired_publication_record_is_not_treated_as_missing(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, expired=True, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "expired"


def test_a_workflow_run_lookup_failure_is_not_a_missing_record(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(500, {"message": "unavailable"})
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "query"


def test_a_same_name_record_from_another_workflow_is_refused(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload(path=".github/workflows/other.yml"))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "guard"
    assert "another workflow" in str(caught.value)


@pytest.mark.parametrize(
    "mismatch",
    [
        {"event": "pull_request"},
        {"head_branch": "main"},
        {"head_sha": "b" * 40},
    ],
)
def test_a_record_from_the_wrong_event_ref_or_revision_is_refused(tmp_path: Path, mismatch: dict) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload(**mismatch))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "guard"
    assert "event, ref or revision" in str(caught.value)


def test_a_branch_and_tag_with_the_same_name_are_not_the_same_ref(tmp_path: Path) -> None:
    """A branch and a tag that share a short name and a commit are not one ref."""
    name = "looper-image-digest-v2.15.64"
    calls: list[str] = []

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        calls.append(url)
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/4/zip"):
            return _http(200, _publication_zip(DIGEST_A))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(
            ScriptedTransport(respond),
            tmp_path,
            refs={
                "refs/heads/v2.15.64": _REVISION,
                "refs/tags/v2.15.64": _REVISION,
            },
        )
    assert caught.value.kind == "guard"
    assert "ref" in str(caught.value)
    assert not any(url.endswith("/artifacts/4/zip") for url in calls)


def test_a_dispatch_from_the_default_branch_targets_the_tag_commit(tmp_path: Path) -> None:
    """workflow_dispatch on the default branch may target the tag's own commit."""
    name = "looper-image-digest-v2.15.64"
    archive = _publication_zip(
        DIGEST_A,
        revision=_REVISION,
        ref="refs/tags/v2.15.64",
        execution_ref="refs/heads/main",
        execution_sha="b" * 40,
        event="workflow_dispatch",
        workflow=".github/workflows/release.yml",
    )

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(
                200,
                _run_payload(event="workflow_dispatch", head_branch="main", head_sha="b" * 40),
            )
        if url.endswith("/artifacts/4/zip"):
            return _http(200, archive)
        raise AssertionError(url)

    found = _fetch(
        ScriptedTransport(respond),
        tmp_path,
        refs={
            "refs/heads/main": "b" * 40,
            "refs/tags/main": None,
            "refs/heads/v2.15.64": None,
            "refs/tags/v2.15.64": _REVISION,
        },
    )
    assert found.outcome == "found"
    assert found.digest == DIGEST_A


def test_a_record_without_an_execution_ref_is_refused(tmp_path: Path) -> None:
    """The archive must carry the execution ref. A current branch tip is not enough."""
    name = "looper-image-digest-v2.15.64"

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/4/zip"):
            return _http(200, _publication_zip(DIGEST_A, execution_ref=None))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "guard"
    assert "execution ref" in str(caught.value)


@pytest.mark.parametrize(
    "fields",
    [
        {"execution_ref": ""},
        {"execution_ref": "v2.15.64"},
        {"ref": None},
        {"revision": None},
        {"revision": "abc"},
        {"execution_sha": None},
    ],
)
def test_a_publication_record_with_a_missing_or_malformed_identity_is_refused(
    tmp_path: Path,
    fields: dict,
) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/4/zip"):
            return _http(200, _publication_zip(DIGEST_A, **fields))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert caught.value.kind == "guard"


def test_an_older_dispatch_is_accepted_after_the_default_branch_moves(tmp_path: Path) -> None:
    """A recorded dispatch stays valid after the default branch points elsewhere."""
    name = "looper-image-digest-v2.15.64"
    old_sha = "b" * 40
    archive = _publication_zip(
        DIGEST_A,
        revision=_REVISION,
        ref="refs/tags/v2.15.64",
        execution_ref="refs/heads/main",
        execution_sha=old_sha,
        event="workflow_dispatch",
        workflow=".github/workflows/release.yml",
    )

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(
                200,
                _run_payload(event="workflow_dispatch", head_branch="main", head_sha=old_sha),
            )
        if url.endswith("/artifacts/4/zip"):
            return _http(200, archive)
        raise AssertionError(url)

    found = _fetch(
        ScriptedTransport(respond),
        tmp_path,
        refs={
            "refs/heads/main": "c" * 40,
            "refs/tags/main": None,
            "refs/heads/v2.15.64": None,
            "refs/tags/v2.15.64": _REVISION,
        },
    )
    assert found.outcome == "found"
    assert found.digest == DIGEST_A


def test_a_recorded_target_commit_that_differs_from_the_tag_is_refused(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"
    archive = _publication_zip(DIGEST_A, revision="d" * 40)

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/4/zip"):
            return _http(200, archive)
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(
            ScriptedTransport(respond),
            tmp_path,
            refs={"refs/tags/v2.15.64": _REVISION, "refs/heads/v2.15.64": None},
        )
    assert caught.value.kind == "guard"
    assert "revision" in str(caught.value)


def test_a_target_tag_at_another_commit_is_refused(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"
    calls: list[str] = []

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        calls.append(url)
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(
                200,
                _run_payload(event="workflow_dispatch", head_branch="main", head_sha="b" * 40),
            )
        if url.endswith("/artifacts/4/zip"):
            return _http(200, _publication_zip(DIGEST_A))
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(
            ScriptedTransport(respond),
            tmp_path,
            refs={
                "refs/heads/main": "b" * 40,
                "refs/tags/v2.15.64": "c" * 40,
            },
        )
    assert caught.value.kind == "guard"
    assert "another commit" in str(caught.value)
    assert not any(url.endswith("/artifacts/4/zip") for url in calls)


def test_an_absent_target_ref_is_refused_before_a_record_is_accepted(tmp_path: Path) -> None:
    """A missing target ref is a guard even when the archive would otherwise match."""
    name = "looper-image-digest-v2.15.64"
    calls: list[str] = []

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        calls.append(url)
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(4, name, run_id=4)]})
        if url.endswith("/actions/runs/4"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/4/zip"):
            return _http(200, _publication_zip(DIGEST_A))
        raise AssertionError(url)

    output = tmp_path / "publication.json"
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(
            ScriptedTransport(respond),
            tmp_path,
            refs={
                "refs/tags/v2.15.64": None,
                "refs/heads/v2.15.64": None,
            },
        )
    assert caught.value.kind == "guard"
    assert "absent" in str(caught.value)
    assert not output.exists()
    assert not any(url.endswith("/artifacts/4/zip") for url in calls)


def test_fetch_record_reads_the_newest_publication(tmp_path: Path) -> None:
    fields = {"ref": "refs/tags/v2.15.65", "execution_ref": "refs/tags/v2.15.65"}
    older = _publication_zip(DIGEST_B, **fields)
    newer = _publication_zip(DIGEST_A, **fields)
    name = "looper-image-digest-v2.15.65"

    def respond(method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if method == "GET" and url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(
                200,
                {
                    "artifacts": [
                        _artifact(1, name, created_at="2026-12-01T00:00:00Z", run_id=1),
                        _artifact(2, name, created_at="2026-12-06T00:00:00Z", run_id=2),
                    ]
                },
            )
        if url.endswith("/actions/runs/1") or url.endswith("/actions/runs/2"):
            return _http(200, _run_payload(head_branch="v2.15.65"))
        if url.endswith("/artifacts/2/zip"):
            return _http(200, newer)
        if url.endswith("/artifacts/1/zip"):
            return _http(200, older)
        raise AssertionError(url)

    output = tmp_path / "publication.json"
    found = _fetch(ScriptedTransport(respond), tmp_path, name, ref="refs/tags/v2.15.65")
    assert found.outcome == "found"
    assert found.digest == DIGEST_A
    assert json.loads(output.read_text(encoding="utf-8"))["index"] == DIGEST_A


def test_a_redirected_artifact_download_does_not_send_the_token(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"
    archive = _publication_zip(DIGEST_A)
    storage: list[dict[str, str]] = []

    def respond(_method: str, url: str, headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            assert headers["authorization"] == "Bearer token"
            return _http(200, {"artifacts": [_artifact(9, name)]})
        if url.endswith("/actions/runs/9"):
            assert headers["authorization"] == "Bearer token"
            return _http(200, _run_payload())
        if url.endswith("/artifacts/9/zip"):
            assert headers["authorization"] == "Bearer token"
            return _http(302, b"", {"location": "https://objects.example/archive.zip"})
        if url == "https://objects.example/archive.zip":
            storage.append(headers)
            return _http(200, archive)
        raise AssertionError(url)

    found = _fetch(ScriptedTransport(respond), tmp_path)
    assert found.digest == DIGEST_A
    assert storage and "authorization" not in storage[0]
    assert "cookie" not in storage[0]
    assert not any(key.startswith("x-github-") for key in storage[0])


def test_an_artifact_redirect_off_https_is_refused(tmp_path: Path) -> None:
    name = "looper-image-digest-v2.15.64"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith(f"/actions/artifacts?name={name}&per_page=100"):
            return _http(200, {"artifacts": [_artifact(9, name)]})
        if url.endswith("/actions/runs/9"):
            return _http(200, _run_payload())
        if url.endswith("/artifacts/9/zip"):
            return _http(302, b"", {"location": "http://objects.example/archive.zip"})
        raise AssertionError(url)

    with pytest.raises(image_release.ReleaseFailure) as caught:
        _fetch(ScriptedTransport(respond), tmp_path)
    assert "HTTPS" in str(caught.value)


def test_urllib_transport_does_not_follow_a_redirect_to_another_host() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Redirect(BaseHTTPRequestHandler):
        location = ""

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", type(self).location)
            self.end_headers()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    class Storage(BaseHTTPRequestHandler):
        seen: list[str] = []

        def do_GET(self) -> None:  # noqa: N802
            type(self).seen.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"zip")

        def log_message(self, _format: str, *_args: object) -> None:
            return

    redirect = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    storage = ThreadingHTTPServer(("127.0.0.1", 0), Storage)
    Redirect.location = f"http://127.0.0.1:{storage.server_port}/archive"
    Storage.seen = []
    threads = [
        threading.Thread(target=redirect.serve_forever, daemon=True),
        threading.Thread(target=storage.serve_forever, daemon=True),
    ]
    for thread in threads:
        thread.start()
    try:
        result = image_release.UrllibTransport(timeout=5).send(
            "GET",
            f"http://127.0.0.1:{redirect.server_port}/repos/foolzzz/looper/actions/artifacts/9/zip",
            {"Authorization": "Bearer secret-token"},
        )
    finally:
        redirect.shutdown()
        storage.shutdown()
    assert result.status == 302
    assert result.headers["location"].startswith("http://127.0.0.1:")
    assert Storage.seen == []


def test_an_existing_tag_without_a_record_is_refused() -> None:
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.publication_plan(existing_digest=DIGEST_A, recorded_digest="")
    assert caught.value.kind == "missing"
    assert "refusing to reuse" in str(caught.value)
    with pytest.raises(image_release.ReleaseFailure) as expired:
        image_release.publication_plan(existing_digest=DIGEST_A, recorded_digest=None)
    assert expired.value.kind == "missing"


def test_a_tag_that_appears_before_the_lock_is_not_overwritten() -> None:
    with pytest.raises(image_release.ReleaseFailure) as missing:
        image_release.confirm_locked_publication(
            decided="build",
            existing_digest=DIGEST_A,
            recorded_digest="",
        )
    assert "queued" in str(missing.value)
    with pytest.raises(image_release.ReleaseFailure) as matched:
        image_release.confirm_locked_publication(
            decided="build",
            existing_digest=DIGEST_A,
            recorded_digest=DIGEST_A,
        )
    assert "queued" in str(matched.value)
    build = image_release.confirm_locked_publication(decided="build", existing_digest=None, recorded_digest=None)
    assert build.action == "build"
    reuse = image_release.confirm_locked_publication(
        decided="reuse",
        existing_digest=DIGEST_A,
        recorded_digest=DIGEST_A,
    )
    assert reuse.action == "reuse"


def test_a_tag_pointing_at_other_content_is_refused_before_a_rebuild() -> None:
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.publication_plan(existing_digest=DIGEST_B, recorded_digest=DIGEST_A)
    assert caught.value.kind == "digest"
    assert "another digest" in str(caught.value)


@pytest.fixture
def publish_index_command(tmp_path, monkeypatch):
    platform_digest = _manifest()[1]
    accepted = dict.fromkeys(image_release.REQUIRED_PLATFORMS, platform_digest)
    manifest = json.dumps(_accepted_index(platform_digest, platform_digest)).encode()
    index_path = tmp_path / "index.json"
    accepted_path = tmp_path / "accepted.json"
    index_path.write_bytes(manifest)
    accepted_path.write_text(json.dumps(accepted))
    monkeypatch.setenv("GITHUB_ACTOR", "release-actor")
    monkeypatch.setenv("GH_TOKEN", "workflow-token")
    return [
        "publish-index", "--manifest", str(index_path), "--tag", "v2.15.66",
        "--accepted", str(accepted_path),
    ], _digest(manifest)


def test_publish_index_exchanges_basic_credentials(publish_index_command, monkeypatch, capsys) -> None:
    command, digest = publish_index_command

    def respond(method, url, headers):
        if method == "GET":
            assert url == "https://ghcr.io/token?service=ghcr.io&scope=repository:foolzzz/looper:pull,push"
            scheme, encoded = headers["authorization"].split(" ", 1)
            assert scheme == "Basic"
            assert base64.b64decode(encoded, validate=True) == b"release-actor:workflow-token"
            return _http(200, {"token": "registry-token"})
        assert method == "PUT"
        assert url == "https://ghcr.io/v2/foolzzz/looper/manifests/v2.15.66"
        assert headers == {"authorization": "Bearer registry-token", "content-type": INDEX_MEDIA}
        return _http(201, b"", {"docker-content-digest": digest})

    transport = ScriptedTransport(respond)
    monkeypatch.setattr(image_release, "UrllibTransport", lambda: transport)
    assert image_release.main(command) == 0
    assert capsys.readouterr().out.strip() == digest
    assert [call[0] for call in transport.calls] == ["GET", "PUT"]


@pytest.mark.parametrize("name", ["GITHUB_ACTOR", "GH_TOKEN"])
def test_publish_index_refuses_empty_credentials(name, publish_index_command, monkeypatch, capsys) -> None:
    command, _ = publish_index_command
    transport = ScriptedTransport(lambda *_: pytest.fail("unexpected registry request"))
    monkeypatch.setattr(image_release, "UrllibTransport", lambda: transport)
    monkeypatch.setenv(name, "")
    assert image_release.main(command) == 1
    assert f"auth: {name} is empty" in capsys.readouterr().err
    assert transport.calls == []


@pytest.mark.parametrize("refused", ["GET", "PUT"])
def test_publish_index_explains_registry_refusal(refused, publish_index_command, monkeypatch, capsys) -> None:
    command, _ = publish_index_command

    def respond(method, _url, _headers):
        if method == refused:
            return _http(403, {})
        assert method == "GET"
        return _http(200, {"token": "registry-token"})

    transport = ScriptedTransport(respond)
    monkeypatch.setattr(image_release, "UrllibTransport", lambda: transport)
    assert image_release.main(command) == 1
    error = capsys.readouterr().err
    if refused == "GET":
        assert "auth:" in error
        assert "refused the token request for the push scope" in error
        assert "authentication-style" in error
        assert image_release.PACKAGE_SETTINGS_PATH not in error
        assert image_release.REPOSITORY_LINK_CHECK not in error
        assert [call[0] for call in transport.calls] == ["GET"]
    else:
        assert "permission:" in error
        assert image_release.PACKAGE_SETTINGS_PATH in error
        assert image_release.REPOSITORY_LINK_CHECK in error
        assert [call[0] for call in transport.calls] == ["GET", "PUT"]


def test_push_failure_command_prints_package_settings_and_repository_link(capsys) -> None:
    assert image_release.main(["push-failure"]) == 0
    text = capsys.readouterr().out
    assert image_release.PACKAGE_SETTINGS_PATH in text
    assert image_release.REPOSITORY_LINK_CHECK in text


def test_token_request_refusal_has_authentication_wording_and_no_package_settings(
    publish_index_command, monkeypatch, capsys
) -> None:
    command, _digest = publish_index_command

    def respond(method, url, _headers):
        assert method == "GET"
        assert "/token?" in url
        return _http(403, {})

    transport = ScriptedTransport(respond)
    monkeypatch.setattr(image_release, "UrllibTransport", lambda: transport)
    assert image_release.main(command) == 1
    text = capsys.readouterr().err
    assert "This is an authentication-style failure during the registry token exchange." in text
    assert image_release.PACKAGE_SETTINGS_PATH not in text
    assert image_release.REPOSITORY_LINK_CHECK not in text
    assert [call[0] for call in transport.calls] == ["GET"]


def test_permission_guidance_names_the_package_settings_path() -> None:
    text = image_release.push_failure_text("permission")
    assert image_release.PACKAGE_SETTINGS_PATH in text
    assert image_release.REPOSITORY_LINK_CHECK in text
    assert "Actions access" in text


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (None, None),
        ("classify", "query"),
        ("assign", "permission"),
        ("visibility-state", "auth"),
        ("visibility", "private"),
        ("anonymous-readback", "digest"),
        ("promotion-state", "permission"),
        ("plan", "query"),
        ("publish-validation", "guard"),
    ],
)
def test_release_script_chain_stops_on_typed_failure(
    failure, kind, publish_index_command, monkeypatch, tmp_path, capsys
) -> None:
    assign, digest = publish_index_command
    tag = "v2.15.66"
    manifest = Path(assign[2]).read_bytes()
    platform, platform_digest = _manifest()
    state = str(tmp_path / "state.json")
    notes = tmp_path / "notes.md"
    notes.write_text(
        "incomplete" if failure == "publish-validation" else "\n".join([
            f"docker pull ghcr.io/foolzzz/looper:{tag}",
            image_release.MOVABLE_LATEST_SENTENCE,
            image_release.PERMANENTLY_PUBLIC_SENTENCE,
        ])
    )
    steps = [
        ("classify", ["classify-version", "--tag", "invalid" if failure == "classify" else tag]),
        ("assign", assign),
        ("visibility-state", ["fetch-state", "--output", state]),
        ("visibility", ["decide-visibility", "--state", state, "--phase", "after"]),
        ("anonymous-readback", ["anonymous-pull", "--reference", tag, "--expected-digest", digest]),
        ("promotion-state", ["fetch-state", "--output", state]),
        ("plan", ["decide-latest", "--state", state, "--candidate", tag]),
        ("publish-validation", ["check-release-notes", "--notes", str(notes), "--version", tag]),
    ]
    events = []
    push_token = "https://ghcr.io/token?service=ghcr.io&scope=repository:foolzzz/looper:pull,push"
    pull_token = push_token.removesuffix(",push")
    manifests = "https://ghcr.io/v2/foolzzz/looper/manifests/"
    package = "https://api.github.com/users/foolzzz/packages/container/looper"
    releases = "https://api.github.com/repos/foolzzz/looper/releases?per_page=100"

    def respond(method, url, headers):
        step = events[-1]
        if url == push_token:
            assert (step, method) == ("assign", "GET")
            return _http(200, {"token": "write-token"})
        if method == "PUT":
            assert (step, url) == ("assign", manifests + tag)
            return _http(403 if failure == step else 201, b"", {"docker-content-digest": digest})
        if url == pull_token:
            assert step == "anonymous-readback"
            assert "authorization" not in headers
            return _http(200, {"token": "read-token"})
        if url.startswith(manifests):
            assert step == "anonymous-readback"
            assert headers["authorization"] == "Bearer read-token"
            bodies = {
                manifests + tag: b"wrong index" if failure == step else manifest,
                manifests + platform_digest: platform,
            }
            return _http(200, bodies[url])
        assert step in {"visibility-state", "promotion-state"}
        if url == package:
            if failure == step:
                return _http(401 if step == "visibility-state" else 403, {})
            return _http(200, {
                "visibility": "private" if failure == "visibility" else "public",
                "repository": {"full_name": "foolzzz/looper"},
            })
        if url == package + "/versions?per_page=100":
            names = [(digest, [tag])]
            if failure == "plan":
                names.extend([(DIGEST_A, ["latest"]), (DIGEST_C, ["latest"])])
            return _http(200, [
                {"name": value, "metadata": {"container": {"tags": tags}}}
                for value, tags in names
            ])
        assert url == releases
        return _http(200, [])

    transport = ScriptedTransport(respond)
    monkeypatch.setattr(image_release, "UrllibTransport", lambda: transport)
    for step, command in steps:
        events.append(step)
        status = image_release.main(command)
        captured = capsys.readouterr()
        if status:
            assert step == failure
            assert kind is not None and f"\n{kind}:" in captured.err
            break
        if step == "anonymous-readback":
            assert captured.out.splitlines() == [
                f"anonymous index {digest}",
                f"anonymous linux/amd64 {platform_digest}",
                f"anonymous linux/arm64 {platform_digest}",
            ]
    expected = [name for name, _ in steps]
    assert events == (expected if failure is None else expected[:expected.index(failure) + 1])
    assert status == (0 if failure is None else 1)
    if failure is None:
        assert [url for method, url, _ in transport.calls if method == "GET" and url.startswith(manifests)] == [
            manifests + tag,
            manifests + platform_digest,
            manifests + platform_digest,
        ]
        jobs = _workflow(WORKFLOWS / "release.yml")["jobs"]
        assert {"classify", "image", "image-reuse"} <= set(jobs["image-plan"]["needs"])
        assert "image-plan" in jobs["publish"]["needs"]
        assert "publish" in jobs["promote"]["needs"]


def test_visibility_gate_blocks_a_missing_or_private_package_without_waiting() -> None:
    missing = _state(visibility=None, package_missing=True, repository=None)
    with pytest.raises(image_release.ReleaseFailure) as before_missing:
        image_release.visibility_decision(phase="before", state=missing)
    assert before_missing.value.kind == "missing"
    assert image_release.PACKAGE_SETTINGS_PATH in str(before_missing.value)
    assert "bootstrap" in str(before_missing.value).lower()
    with pytest.raises(image_release.ReleaseFailure) as after_missing:
        image_release.visibility_decision(phase="after", state=missing)
    assert image_release.RERUN_STEPS in str(after_missing.value)

    private = _state(visibility="private")
    before = image_release.visibility_decision(phase="before", state=private)
    assert before.push_allowed is True and before.release_allowed is False
    with pytest.raises(image_release.ReleaseFailure) as after_private:
        image_release.visibility_decision(phase="after", state=private)
    assert after_private.value.kind == "private"
    assert image_release.PACKAGE_SETTINGS_PATH in str(after_private.value)
    assert image_release.REPOSITORY_LINK_CHECK in str(after_private.value)
    assert image_release.RERUN_STEPS in str(after_private.value)

    internal = _state(visibility="internal")
    with pytest.raises(image_release.ReleaseFailure) as after_internal:
        image_release.visibility_decision(phase="after", state=internal)
    assert after_internal.value.kind == "private"

    public = image_release.visibility_decision(phase="after", state=_state(visibility="public"))
    assert public.release_allowed is True
    linked = _state(visibility="public", repository="other/looper")
    with pytest.raises(image_release.ReleaseFailure) as wrong_repo:
        image_release.visibility_decision(phase="before", state=linked)
    assert "other/looper" in str(wrong_repo.value)


def test_package_query_errors_do_not_look_like_a_missing_package() -> None:
    for kind in ("auth", "permission", "query", "network"):
        state = _state(error_kind=kind, error_message=f"{kind} failed", visibility=None, package_missing=False)
        with pytest.raises(image_release.ReleaseFailure) as caught:
            image_release.visibility_decision(phase="before", state=state)
        assert caught.value.kind == kind


def test_anonymous_pull_checks_both_platforms_and_ignores_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "not-a-registry-token"
    monkeypatch.setenv("GH_TOKEN", secret)
    monkeypatch.setenv("GITHUB_TOKEN", secret)
    amd64, amd64_digest = _manifest()
    arm64, arm64_digest = _manifest()
    index, index_digest = _index(
        [
            _platform(amd64_digest, "amd64"),
            _platform(arm64_digest, "arm64"),
            _platform(DIGEST_C, "amd64", attestation=True),
        ]
    )
    bodies = {
        "https://ghcr.io/v2/foolzzz/looper/manifests/v2.15.64": index,
        f"https://ghcr.io/v2/foolzzz/looper/manifests/{amd64_digest}": amd64,
        f"https://ghcr.io/v2/foolzzz/looper/manifests/{arm64_digest}": arm64,
    }

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.startswith("https://ghcr.io/token?"):
            return _http(200, {"token": "anonymous-bearer"})
        body = bodies[url]
        return _http(200, body, {"docker-content-digest": _digest(body)})

    transport = ScriptedTransport(respond)
    found = image_release.anonymous_pull(
        reference="v2.15.64",
        expected_index_digest=index_digest,
        transport=transport,
    )
    assert found["index"] == index_digest
    assert found["linux/amd64"] == amd64_digest
    assert found["linux/arm64"] == arm64_digest
    token_call = transport.calls[0]
    assert token_call[1].startswith("https://ghcr.io/token?")
    assert "authorization" not in token_call[2]
    assert secret not in json.dumps(transport.calls)
    for call in transport.calls[1:]:
        assert call[2].get("authorization") == "Bearer anonymous-bearer"


def test_anonymous_pull_rejects_a_single_platform_manifest_and_an_extra_platform() -> None:
    single, single_digest = _manifest()

    def respond_single(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if "/token?" in url:
            return _http(200, {"access_token": "anonymous-bearer"})
        return _http(200, single, {"docker-content-digest": single_digest})

    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.anonymous_pull(
            reference="v2.15.64",
            expected_index_digest=single_digest,
            transport=ScriptedTransport(respond_single),
        )
    assert "multi-arch" in str(caught.value)

    amd64, amd64_digest = _manifest()
    extra, extra_digest = _manifest()
    index, index_digest = _index(
        [_platform(amd64_digest, "amd64"), _platform(extra_digest, "arm64"), _platform(extra_digest, "ppc64le")]
    )

    def respond_extra(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if "/token?" in url:
            return _http(200, {"token": "anonymous-bearer"})
        if url.endswith("v2.15.64"):
            return _http(200, index, {"docker-content-digest": index_digest})
        return _http(200, extra, {"docker-content-digest": _digest(extra)})

    with pytest.raises(image_release.ReleaseFailure) as extra_caught:
        image_release.anonymous_pull(
            reference="v2.15.64",
            expected_index_digest=index_digest,
            transport=ScriptedTransport(respond_extra),
        )
    assert "unexpected platforms" in str(extra_caught.value)


def test_anonymous_pull_rejects_a_digest_mismatch() -> None:
    amd64, amd64_digest = _manifest()
    arm64, arm64_digest = _manifest()
    index, index_digest = _index([_platform(amd64_digest, "amd64"), _platform(arm64_digest, "arm64")])

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if "/token?" in url:
            return _http(200, {"token": "anonymous-bearer"})
        if url.endswith(f"/{amd64_digest}"):
            return _http(200, amd64, {"docker-content-digest": amd64_digest})
        if url.endswith(f"/{arm64_digest}"):
            return _http(200, arm64, {"docker-content-digest": arm64_digest})
        return _http(200, index, {"docker-content-digest": index_digest})

    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.anonymous_pull(
            reference="v2.15.64",
            expected_index_digest=DIGEST_A,
            transport=ScriptedTransport(respond),
        )
    assert caught.value.kind == "digest"
    assert index_digest != DIGEST_A


def test_fetch_state_keeps_query_failures_distinct_from_a_missing_package() -> None:
    releases = [{"tag_name": "v2.15.62", "draft": False, "prerelease": False}]

    def missing(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/looper"):
            return _http(404, {"message": "not found"})
        return _http(200, releases)

    state = image_release.fetch_state(ScriptedTransport(missing), "token")
    assert state.package_missing is True and state.error_kind is None
    assert state.releases[0].version == (2, 15, 62)

    def status_for(status: int, body: dict):
        def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
            return _http(status, body)

        return respond

    auth = image_release.fetch_state(ScriptedTransport(status_for(401, {"message": "bad"})), "token")
    assert auth.error_kind == "auth"
    denied = image_release.fetch_state(ScriptedTransport(status_for(403, {"message": "no"})), "token")
    assert denied.error_kind == "permission"
    limited = image_release.fetch_state(
        ScriptedTransport(status_for(403, {"message": "API rate limit exceeded"})), "token"
    )
    assert limited.error_kind == "query"
    empty = image_release.fetch_state(ScriptedTransport(status_for(200, {})), "")
    assert empty.error_kind == "auth"


def _pagination_header(link: str) -> dict[str, str]:
    return {"link": f'<{link}>; rel="next"'}


def _named_repository_endpoint() -> str:
    return f"{image_release.API}/repos/{image_release.REPOSITORY}"


def _repository_identity(repository_id: int) -> dict[str, object]:
    return {"id": repository_id, "full_name": image_release.REPOSITORY}


def _release_collection() -> str:
    return f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100"


def _artifact_collection() -> str:
    return f"{image_release.API}/repos/{image_release.REPOSITORY}/actions/artifacts?per_page=100"


def _numeric_release_page(repository_id: int, page: int) -> str:
    return f"{image_release.API}/repositories/{repository_id}/releases?per_page=100&page={page}"


def _numeric_artifact_page(repository_id: int, page: int) -> str:
    return (
        f"{image_release.API}/repositories/{repository_id}/actions/artifacts"
        f"?per_page=100&page={page}"
    )


def _call_urls(transport: ScriptedTransport) -> list[str]:
    return [url for _method, url, _headers in transport.calls]


def _credentialed_calls(transport: ScriptedTransport) -> list[tuple[str, str]]:
    return [
        (url, headers.get("authorization", ""))
        for _method, url, headers in transport.calls
    ]


def _assert_link_was_not_requested(transport: ScriptedTransport, link: str, message: str) -> None:
    """The refusal is about the requests that were issued, not the guard's return value."""
    requested = _credentialed_calls(transport)
    assert link not in [url for url, _authorization in requested]
    assert [url for url, authorization in requested if url == link and authorization] == []
    assert "refusing a pagination link" in message
    assert repr(link) in message
    assert "did not finish" not in message
    assert any(
        reason in message
        for reason in (
            "whitespace or a control character",
            "userinfo",
            "fragment",
            "not https",
            "not the GitHub API host",
            "not canonical",
            "not a repository or package collection",
            "different collection",
            "different repository",
            "different package",
        )
    )


def _assert_link_was_credentialed(transport: ScriptedTransport, link: str) -> None:
    assert any(
        url == link and authorization == "Bearer token"
        for url, authorization in _credentialed_calls(transport)
    )


def _release_page(version: str) -> dict[str, object]:
    return {"tag_name": version, "draft": False, "prerelease": False}


def _package_version(tag: str, digest: str) -> dict[str, object]:
    return {"name": digest, "metadata": {"container": {"tags": [tag]}}}


def _hostile_release_links() -> list[tuple[str, str]]:
    """Next-page URLs that must not receive the release token."""
    api = image_release.API
    owner, repository = image_release.REPOSITORY.split("/", 1)
    same = f"{api}/repos/{owner}/{repository}/releases"
    return [
        ("other-host", f"https://evil.example/repos/{owner}/{repository}/releases?page=2"),
        ("host-suffix", f"https://api.github.com.evil/repos/{owner}/{repository}/releases?page=2"),
        ("host-prefix", f"https://notapi.github.com/repos/{owner}/{repository}/releases?page=2"),
        ("host-lookalike", f"https://notapi.github.com.evil/repos/{owner}/{repository}/releases?page=2"),
        ("userinfo-host-confusion", f"https://api.github.com@evil.example/repos/{owner}/{repository}/releases?page=2"),
        ("userinfo-credentials", f"https://user:secret@api.github.com/repos/{owner}/{repository}/releases?page=2"),
        ("http-scheme", f"http://api.github.com/repos/{owner}/{repository}/releases?page=2"),
        ("different-collection", f"{api}/repos/{owner}/{repository}/issues?page=2"),
        ("numeric-different-collection", f"{api}/repositories/123456/issues?page=2"),
        ("non-numeric-repository-id", f"{api}/repositories/abc/releases?page=2"),
        ("mixed-repository-id", f"{api}/repositories/123abc/releases?page=2"),
        ("unicode-digit-repository-id", f"{api}/repositories/\u0661\u0662\u0663/releases?page=2"),
        ("leading-zero-repository-id", f"{api}/repositories/0123456/releases?page=2"),
        ("uppercase-host", f"https://API.GITHUB.COM/repos/{owner}/{repository}/releases?page=2"),
        ("trailing-dot-host", f"https://api.github.com./repos/{owner}/{repository}/releases?page=2"),
        ("explicit-port", f"https://api.github.com:443/repos/{owner}/{repository}/releases?page=2"),
        ("tail-prefix", f"{api}/repos/{owner}/{repository}/releases-extra?page=2"),
        ("extra-path-segment", f"{api}/repos/{owner}/{repository}/releases/1?page=2"),
        ("first-segment-repos-prefix", f"{api}/repos-extra/{owner}/{repository}/releases?page=2"),
        ("first-segment-repositories-prefix", f"{api}/repositories-extra/123456/releases?page=2"),
        ("cross-repository", f"{api}/repos/other-owner/other-repo/releases?page=2"),
        ("same-owner-other-repository", f"{api}/repos/{owner}/other-repo/releases?page=2"),
        ("other-owner-same-repository-name", f"{api}/repos/other-owner/{repository}/releases?page=2"),
        ("dot-segments", f"{api}/repos/./../releases?page=2"),
        ("dot-dot-repository-segment", f"{api}/repos/{owner}/../releases?page=2"),
        ("encoded-dot-segments", f"{api}/repos/%2e/%2e%2e/releases?page=2"),
        ("empty-segment", f"{api}/repos/{owner}//{repository}/releases?page=2"),
        ("encoded-slash-segment", f"{api}/repos/{owner}%2F{repository}/other-repo/releases?page=2"),
        ("tab-before-path", f"https://api.github.com\t/repos/{owner}/{repository}/releases?page=2"),
        ("newline-in-link", same + "?page=2\n"),
        ("carriage-return-in-link", same + "?page=2\r"),
        ("fragment", same + "?page=2#next"),
        ("backslash-host", f"https://api.github.com\\@evil.example/repos/{owner}/{repository}/releases?page=2"),
    ]


def _hostile_artifact_links() -> list[tuple[str, str]]:
    api = image_release.API
    owner, repository = image_release.REPOSITORY.split("/", 1)
    same = f"{api}/repos/{owner}/{repository}/actions/artifacts"
    return [
        ("cross-repository", f"{api}/repos/other-owner/other-repo/actions/artifacts?page=2"),
        ("same-owner-other-repository", f"{api}/repos/{owner}/other-repo/actions/artifacts?page=2"),
        ("other-owner-same-repository-name", f"{api}/repos/other-owner/{repository}/actions/artifacts?page=2"),
        ("dot-segments", f"{api}/repos/./../actions/artifacts?page=2"),
        ("dot-dot-repository-segment", f"{api}/repos/{owner}/../actions/artifacts?page=2"),
        ("encoded-dot-segments", f"{api}/repos/%2e/%2e%2e/actions/artifacts?page=2"),
        ("different-collection", f"{api}/repos/{owner}/{repository}/actions/artifacts-extra?page=2"),
        ("first-segment-prefix", f"{api}/repos-extra/{owner}/{repository}/actions/artifacts?page=2"),
        ("other-host", f"https://evil.example/repos/{owner}/{repository}/actions/artifacts?page=2"),
        ("userinfo-credentials", f"https://user:secret@api.github.com/repos/{owner}/{repository}/actions/artifacts?page=2"),
        ("uppercase-host", f"https://API.GITHUB.COM/repos/{owner}/{repository}/actions/artifacts?page=2"),
        ("trailing-dot-host", f"https://api.github.com./repos/{owner}/{repository}/actions/artifacts?page=2"),
        ("tab-before-path", f"https://api.github.com\t/repos/{owner}/{repository}/actions/artifacts?page=2"),
        ("newline-in-link", same + "?page=2\n"),
        ("non-numeric-repository-id", f"{api}/repositories/abc/actions/artifacts?page=2"),
    ]


def _hostile_package_links() -> list[tuple[str, str]]:
    api = image_release.API
    owner = image_release.OWNER
    package = image_release.PACKAGE
    same = f"{api}/users/{owner}/packages/container/{package}/versions"
    return [
        ("other-owner", f"{api}/users/other-owner/packages/container/{package}/versions?page=2"),
        ("other-package-type", f"{api}/users/{owner}/packages/npm/{package}/versions?page=2"),
        ("other-package-name", f"{api}/users/{owner}/packages/container/other-package/versions?page=2"),
        ("tail-prefix", f"{api}/users/{owner}/packages/container/{package}/versions-extra?page=2"),
        ("dot-segment", f"{api}/users/./packages/container/{package}/versions?page=2"),
        ("encoded-dot-segment", f"{api}/users/%2e%2e/packages/container/{package}/versions?page=2"),
        ("first-segment-prefix", f"{api}/users-extra/{owner}/packages/container/{package}/versions?page=2"),
        ("org-form", f"{api}/orgs/{owner}/packages/container/{package}/versions?page=2"),
        ("other-host", f"https://evil.example/users/{owner}/packages/container/{package}/versions?page=2"),
        (
            "userinfo-credentials",
            "https://user:secret@api.github.com/users/"
            f"{owner}/packages/container/{package}/versions?page=2",
        ),
        ("newline-in-link", same + "?page=2\n"),
        ("cross-repository", f"{api}/repos/other-owner/other-repo/releases?page=2"),
    ]


_HOSTILE_RELEASE_LINKS = _hostile_release_links()
_HOSTILE_ARTIFACT_LINKS = _hostile_artifact_links()
_HOSTILE_PACKAGE_LINKS = _hostile_package_links()


def test_fetch_state_refuses_a_pagination_link_outside_the_api() -> None:
    link = "https://evil.example/versions?page=2"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/looper"):
            return _http(200, {"visibility": "public", "repository": {"full_name": "foolzzz/looper"}})
        if "/versions" in url:
            return _http(200, [], _pagination_header(link))
        return _http(200, [])

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    assert "pagination" in state.error_message
    _assert_link_was_not_requested(transport, link, state.error_message)


def test_fetch_state_follows_numeric_repository_release_pagination() -> None:
    first = [_release_page("v2.15.65")]
    second = [_release_page("v2.15.64")]
    page = "https://api.github.com/repositories/123456/releases?per_page=100&page=2"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/looper"):
            return _http(404, {"message": "not found"})
        if url == _named_repository_endpoint():
            return _http(200, _repository_identity(123456))
        if url == page:
            return _http(200, second)
        return _http(200, first, _pagination_header(page))

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.package_missing is True
    assert state.error_kind is None
    assert [release.version for release in state.releases] == [(2, 15, 65), (2, 15, 64)]
    _assert_link_was_credentialed(transport, page)


def test_fetch_state_follows_a_named_releases_page() -> None:
    page = f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100&page=2"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/looper"):
            return _http(404, {"message": "not found"})
        if url == page:
            return _http(200, [_release_page("v2.15.64")])
        return _http(200, [_release_page("v2.15.65")], _pagination_header(page))

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind is None
    assert [release.version for release in state.releases] == [(2, 15, 65), (2, 15, 64)]
    _assert_link_was_credentialed(transport, page)


def test_fetch_state_follows_container_package_version_pagination() -> None:
    versions = (
        f"{image_release.API}/users/{image_release.OWNER}/packages/container/"
        f"{image_release.PACKAGE}/versions?per_page=100"
    )
    page = versions + "&page=2"
    releases = f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100"
    package = f"{image_release.API}/users/{image_release.OWNER}/packages/container/{image_release.PACKAGE}"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == package:
            return _http(200, {"visibility": "public", "repository": {"full_name": image_release.REPOSITORY}})
        if url == versions:
            return _http(200, [_package_version("v2.15.66", DIGEST_A)], _pagination_header(page))
        if url == page:
            return _http(200, [_package_version("v2.15.65", DIGEST_B)])
        if url == releases:
            return _http(200, [_release_page("v2.15.66")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind is None
    assert state.package_missing is False
    assert {tag.name for tag in state.tags} == {"v2.15.66", "v2.15.65"}
    _assert_link_was_credentialed(transport, page)


def test_fetch_state_follows_numeric_user_package_version_pagination() -> None:
    versions = (
        f"{image_release.API}/users/{image_release.OWNER}/packages/container/"
        f"{image_release.PACKAGE}/versions?per_page=100"
    )
    user_endpoint = f"{image_release.API}/users/{image_release.OWNER}"
    page2 = f"{image_release.API}/user/5143340/packages/container/{image_release.PACKAGE}/versions?per_page=100&page=2"
    page3 = f"{image_release.API}/user/5143340/packages/container/{image_release.PACKAGE}/versions?per_page=100&page=3"
    releases = f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100"
    package = f"{image_release.API}/users/{image_release.OWNER}/packages/container/{image_release.PACKAGE}"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == package:
            return _http(200, {"visibility": "public", "repository": {"full_name": image_release.REPOSITORY}})
        if url == user_endpoint:
            return _http(200, {"id": 5143340})
        if url == versions:
            return _http(200, [_package_version("v2.15.80", DIGEST_A)], _pagination_header(page2))
        if url == page2:
            return _http(200, [_package_version("v2.15.79", DIGEST_B)], _pagination_header(page3))
        if url == page3:
            return _http(200, [_package_version("v2.15.78", DIGEST_C)])
        if url == releases:
            return _http(200, [_release_page("v2.15.80")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind is None
    assert state.package_missing is False
    assert {tag.name for tag in state.tags} == {"v2.15.80", "v2.15.79", "v2.15.78"}
    assert _call_urls(transport).count(user_endpoint) == 1
    _assert_link_was_credentialed(transport, page2)
    _assert_link_was_credentialed(transport, page3)


def test_fetch_state_refuses_numeric_user_package_pagination_with_wrong_owner_or_package() -> None:
    versions = (
        f"{image_release.API}/users/{image_release.OWNER}/packages/container/"
        f"{image_release.PACKAGE}/versions?per_page=100"
    )
    user_endpoint = f"{image_release.API}/users/{image_release.OWNER}"
    package = f"{image_release.API}/users/{image_release.OWNER}/packages/container/{image_release.PACKAGE}"
    wrong_owner = f"{image_release.API}/user/9999999/packages/container/{image_release.PACKAGE}/versions?per_page=100&page=2"
    wrong_pkg = f"{image_release.API}/user/5143340/packages/container/other/versions?per_page=100&page=2"

    for hostile in (wrong_owner, wrong_pkg):
        def respond(_method: str, url: str, _headers: dict[str, str], target: str = hostile) -> image_release.HttpResult:
            if url == package:
                return _http(200, {"visibility": "public", "repository": {"full_name": image_release.REPOSITORY}})
            if url == user_endpoint:
                return _http(200, {"id": 5143340})
            if url == versions:
                return _http(200, [_package_version("v2.15.80", DIGEST_A)], _pagination_header(target))
            return _http(500, {"message": "unexpected url"})

        transport = ScriptedTransport(respond)
        state = image_release.fetch_state(transport, "token")
        assert state.error_kind == "query"
        _assert_link_was_not_requested(transport, hostile, state.error_message)


def test_fetch_state_pins_the_numeric_repository_id_across_release_pages() -> None:
    releases = f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100"
    page = f"{image_release.API}/repositories/123456/releases?per_page=100&page=2"
    switched = f"{image_release.API}/repositories/999999/releases?per_page=100&page=3"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        if url == _named_repository_endpoint():
            return _http(200, _repository_identity(123456))
        if url == releases:
            return _http(200, [_release_page("v2.15.66")], _pagination_header(page))
        if url == page:
            return _http(200, [_release_page("v2.15.65")], _pagination_header(switched))
        if url == switched:
            return _http(200, [_release_page("v2.15.64")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    assert _call_urls(transport).count(_named_repository_endpoint()) == 1
    _assert_link_was_credentialed(transport, page)
    _assert_link_was_not_requested(transport, switched, state.error_message)


def test_fetch_state_follows_several_pages_for_the_same_numeric_repository() -> None:
    releases = f"{image_release.API}/repos/{image_release.REPOSITORY}/releases?per_page=100"
    page = f"{image_release.API}/repositories/123456/releases?per_page=100&page=2"
    again = f"{image_release.API}/repositories/123456/releases?per_page=100&page=3"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        if url == _named_repository_endpoint():
            return _http(200, _repository_identity(123456))
        if url == releases:
            return _http(200, [_release_page("v2.15.66")], _pagination_header(page))
        if url == page:
            return _http(200, [_release_page("v2.15.65")], _pagination_header(again))
        if url == again:
            return _http(200, [_release_page("v2.15.64")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind is None
    assert [release.version for release in state.releases] == [(2, 15, 66), (2, 15, 65), (2, 15, 64)]
    assert _call_urls(transport).count(_named_repository_endpoint()) == 1
    _assert_link_was_credentialed(transport, page)
    _assert_link_was_credentialed(transport, again)


def test_artifact_pages_follows_numeric_repository_pagination() -> None:
    first = [{"id": 1}]
    second = [{"id": 2}]
    collection = f"{image_release.API}/repos/{image_release.REPOSITORY}/actions/artifacts?per_page=100"
    page = f"{image_release.API}/repositories/123456/actions/artifacts?per_page=100&page=2"
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == _named_repository_endpoint():
            return _http(200, _repository_identity(123456))
        if url == page:
            return _http(200, {"artifacts": second})
        return _http(200, {"artifacts": first}, _pagination_header(page))

    transport = ScriptedTransport(respond)
    assert image_release._artifact_pages(transport, collection, headers) == first + second
    _assert_link_was_credentialed(transport, page)


def test_artifact_pages_pins_the_numeric_repository_id_across_pages() -> None:
    collection = f"{image_release.API}/repos/{image_release.REPOSITORY}/actions/artifacts?per_page=100"
    page = f"{image_release.API}/repositories/123456/actions/artifacts?per_page=100&page=2"
    switched = f"{image_release.API}/repositories/999999/actions/artifacts?per_page=100&page=3"
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == _named_repository_endpoint():
            return _http(200, _repository_identity(123456))
        if url == collection:
            return _http(200, {"artifacts": [{"id": 1}]}, _pagination_header(page))
        if url == page:
            return _http(200, {"artifacts": [{"id": 2}]}, _pagination_header(switched))
        if url == switched:
            return _http(200, {"artifacts": [{"id": 3}]})
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release._artifact_pages(transport, collection, headers)
    assert caught.value.kind == "query"
    assert _call_urls(transport).count(_named_repository_endpoint()) == 1
    _assert_link_was_credentialed(transport, page)
    _assert_link_was_not_requested(transport, switched, str(caught.value))


def test_fetch_state_refuses_a_numeric_page_for_a_different_repository() -> None:
    """A numeric continuation must match the id from the named repository endpoint."""
    releases = _release_collection()
    repository = _named_repository_endpoint()
    foreign = _numeric_release_page(999999, 2)
    further = _numeric_release_page(999999, 3)

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        if url == repository:
            return _http(200, _repository_identity(123456))
        if url == releases:
            return _http(200, [_release_page("v2.15.66")], _pagination_header(foreign))
        if url == foreign:
            return _http(200, [_release_page("v2.15.65")], _pagination_header(further))
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    assert "123456" in state.error_message
    assert "999999" in state.error_message
    urls = _call_urls(transport)
    assert repository in urls
    assert foreign not in urls
    assert further not in urls
    _assert_link_was_not_requested(transport, foreign, state.error_message)


def test_artifact_pages_refuses_a_numeric_page_for_a_different_repository() -> None:
    collection = _artifact_collection()
    repository = _named_repository_endpoint()
    foreign = _numeric_artifact_page(999999, 2)
    further = _numeric_artifact_page(999999, 3)
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == repository:
            return _http(200, _repository_identity(123456))
        if url == collection:
            return _http(200, {"artifacts": [{"id": 1}]}, _pagination_header(foreign))
        if url == foreign:
            return _http(200, {"artifacts": [{"id": 2}]}, _pagination_header(further))
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release._artifact_pages(transport, collection, headers)
    message = str(caught.value)
    assert caught.value.kind == "query"
    assert "123456" in message
    assert "999999" in message
    urls = _call_urls(transport)
    assert repository in urls
    assert foreign not in urls
    assert further not in urls
    _assert_link_was_not_requested(transport, foreign, message)


def test_fetch_state_follows_a_numeric_page_after_resolving_the_repository_id() -> None:
    releases = _release_collection()
    repository = _named_repository_endpoint()
    page = _numeric_release_page(123456, 2)

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        if url == repository:
            return _http(200, _repository_identity(123456))
        if url == releases:
            return _http(200, [_release_page("v2.15.66")], _pagination_header(page))
        if url == page:
            return _http(200, [_release_page("v2.15.65")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind is None
    assert [release.version for release in state.releases] == [(2, 15, 66), (2, 15, 65)]
    urls = _call_urls(transport)
    assert urls.index(repository) < urls.index(page)
    _assert_link_was_credentialed(transport, repository)
    _assert_link_was_credentialed(transport, page)


def test_artifact_pages_follows_a_numeric_page_after_resolving_the_repository_id() -> None:
    collection = _artifact_collection()
    repository = _named_repository_endpoint()
    page = _numeric_artifact_page(123456, 2)
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == repository:
            return _http(200, _repository_identity(123456))
        if url == collection:
            return _http(200, {"artifacts": [{"id": 1}]}, _pagination_header(page))
        if url == page:
            return _http(200, {"artifacts": [{"id": 2}]})
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    assert image_release._artifact_pages(transport, collection, headers) == [{"id": 1}, {"id": 2}]
    urls = _call_urls(transport)
    assert urls.index(repository) < urls.index(page)
    _assert_link_was_credentialed(transport, page)


@pytest.mark.parametrize("failure", ["status", "missing-id"])
def test_fetch_state_refuses_numeric_pagination_when_repository_resolution_fails(failure: str) -> None:
    releases = _release_collection()
    repository = _named_repository_endpoint()
    page = _numeric_release_page(123456, 2)

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        if url == repository:
            if failure == "status":
                return _http(500, {"message": "unavailable"})
            return _http(200, {"full_name": image_release.REPOSITORY})
        if url == releases:
            return _http(200, [_release_page("v2.15.66")], _pagination_header(page))
        if url == page:
            return _http(200, [_release_page("v2.15.65")])
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    assert "cannot resolve repository" in state.error_message
    if failure == "status":
        assert "500" in state.error_message
    else:
        assert "no id" in state.error_message
    urls = _call_urls(transport)
    assert repository in urls
    assert page not in urls


@pytest.mark.parametrize("failure", ["status", "missing-id"])
def test_artifact_pages_refuses_numeric_pagination_when_repository_resolution_fails(failure: str) -> None:
    collection = _artifact_collection()
    repository = _named_repository_endpoint()
    page = _numeric_artifact_page(123456, 2)
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == repository:
            if failure == "status":
                return _http(500, {"message": "unavailable"})
            return _http(200, {"id": None})
        if url == collection:
            return _http(200, {"artifacts": [{"id": 1}]}, _pagination_header(page))
        if url == page:
            return _http(200, {"artifacts": [{"id": 2}]})
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release._artifact_pages(transport, collection, headers)
    message = str(caught.value)
    assert caught.value.kind == "query"
    assert "cannot resolve repository" in message
    if failure == "status":
        assert "500" in message
    else:
        assert "no id" in message
    urls = _call_urls(transport)
    assert repository in urls
    assert page not in urls


@pytest.mark.parametrize(("case_id", "link"), _HOSTILE_RELEASE_LINKS, ids=[case for case, _link in _HOSTILE_RELEASE_LINKS])
def test_fetch_state_refuses_pagination_links_outside_the_same_collection(case_id: str, link: str) -> None:
    del case_id

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/" + image_release.PACKAGE):
            return _http(404, {"message": "not found"})
        return _http(200, [], _pagination_header(link))

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    _assert_link_was_not_requested(transport, link, state.error_message)
    assert len(transport.calls) == 2


@pytest.mark.parametrize(("case_id", "link"), _HOSTILE_ARTIFACT_LINKS, ids=[case for case, _link in _HOSTILE_ARTIFACT_LINKS])
def test_artifact_pages_refuses_pagination_links_outside_the_same_collection(case_id: str, link: str) -> None:
    del case_id
    collection = f"{image_release.API}/repos/{image_release.REPOSITORY}/actions/artifacts?per_page=100"
    headers = {"Authorization": "Bearer token"}

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        return _http(200, {"artifacts": [{"id": 1}]}, _pagination_header(link))

    transport = ScriptedTransport(respond)
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release._artifact_pages(transport, collection, headers)
    assert caught.value.kind == "query"
    _assert_link_was_not_requested(transport, link, str(caught.value))
    assert len(transport.calls) == 1


@pytest.mark.parametrize(("case_id", "link"), _HOSTILE_PACKAGE_LINKS, ids=[case for case, _link in _HOSTILE_PACKAGE_LINKS])
def test_fetch_state_refuses_package_version_pagination_outside_the_same_package(case_id: str, link: str) -> None:
    del case_id
    package = f"{image_release.API}/users/{image_release.OWNER}/packages/container/{image_release.PACKAGE}"

    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url == package:
            return _http(200, {"visibility": "public", "repository": {"full_name": image_release.REPOSITORY}})
        if "/versions" in url or "/releases" in url or "/repos/" in url:
            return _http(200, [], _pagination_header(link))
        return _http(500, {"message": "unexpected url"})

    transport = ScriptedTransport(respond)
    state = image_release.fetch_state(transport, "token")
    assert state.error_kind == "query"
    _assert_link_was_not_requested(transport, link, state.error_message)


def test_release_notes_require_a_bounded_pull_command_or_image_reference() -> None:
    """A longer tag that only prefixes v2.15.66 does not satisfy the v2.15.66 check."""
    sentences = (
        image_release.MOVABLE_LATEST_SENTENCE
        + "\n"
        + image_release.PERMANENTLY_PUBLIC_SENTENCE
        + "\n"
    )
    pull = "docker pull ghcr.io/foolzzz/looper:v2.15.66"
    reference = "ghcr.io/foolzzz/looper:v2.15.66"
    for prefixed in (
        "docker pull ghcr.io/foolzzz/looper:v2.15.660",
        "docker pull ghcr.io/foolzzz/looper:v2.15.66-rc1",
        "ghcr.io/foolzzz/looper:v2.15.660",
        "ghcr.io/foolzzz/looper:v2.15.66-rc1",
    ):
        errors = image_release.release_note_errors(prefixed + "\n" + sentences, "2.15.66")
        assert errors == [f"release notes must contain `{pull}`"]
    assert image_release.release_note_errors(f"`{pull}`\n" + sentences, "2.15.66") == []
    assert image_release.release_note_errors(f"Use `{reference}`.\n" + sentences, "2.15.66") == []
    missing = image_release.release_note_errors(pull + "\n", "2.15.66")
    assert all(pull not in item for item in missing)
    assert any(image_release.MOVABLE_LATEST_SENTENCE in item for item in missing)
    assert any(image_release.PERMANENTLY_PUBLIC_SENTENCE in item for item in missing)


def test_release_notes_gain_image_sentences_only_at_the_first_image() -> None:
    assert image_release.release_note_errors("no image text", "2.15.65") == []
    errors = image_release.release_note_errors("notes", "2.15.66")
    assert any("docker pull ghcr.io/foolzzz/looper:v2.15.66" in item for item in errors)
    assert any(image_release.MOVABLE_LATEST_SENTENCE in item for item in errors)
    assert any(image_release.PERMANENTLY_PUBLIC_SENTENCE in item for item in errors)
    later = image_release.release_note_errors(
        "docker pull ghcr.io/foolzzz/looper:v2.15.67\nThe latest tag is movable.\n",
        "2.15.67",
    )
    assert later == []


def test_expected_sha_must_equal_the_dispatched_commit() -> None:
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _guard(expected_sha="b" * 40, github_sha="a" * 40)
    assert caught.value.kind == "guard"
    assert "expected_sha" in str(caught.value)
    with pytest.raises(image_release.ReleaseFailure):
        _guard(expected_sha="abc", github_sha="abc")
    _guard()


def test_bootstrap_refuses_a_fork_another_branch_or_a_missing_confirmation() -> None:
    for overrides in (
        {"event_name": "push"},
        {"repository": "other/looper"},
        {"fork": "true"},
        {"fork": "True"},
        {"ref": "refs/heads/feature"},
        {"confirm": "false"},
        {"confirm": ""},
    ):
        with pytest.raises(image_release.ReleaseFailure) as caught:
            _guard(**overrides)
        assert caught.value.kind == "guard"
    _guard(confirm="True")


def test_admin_instructions_name_the_package_settings_path() -> None:
    text = image_release.admin_instructions(digest=DIGEST_A, tag="bootstrap-9", subject="Bootstrap image")
    assert image_release.PACKAGE_SETTINGS_PATH in text
    assert DIGEST_A in text
    assert "ghcr.io/foolzzz/looper:bootstrap-9" in text
    assert "not logged in" in text


def test_packages_write_is_absent_from_pull_request_and_branch_push_jobs() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        doc = _workflow(path)
        assert not _grants_packages_write(doc.get("permissions")), path.name
        triggers = _triggers(doc)
        tags_only = "push" in triggers and _push_is_tags_only(triggers.get("push"))
        dispatch_only = set(triggers) == {"workflow_dispatch"}
        for name, job in doc["jobs"].items():
            granted = _grants_packages_write(_effective_permissions(doc, job))
            if "pull_request" in triggers or ("push" in triggers and not tags_only):
                assert not granted, f"{path.name}:{name}"
            elif tags_only:
                if granted:
                    assert name in {"image", "promote"}, f"{path.name}:{name}"
            elif dispatch_only:
                if granted:
                    assert name == "push", f"{path.name}:{name}"
            else:
                assert not granted, f"{path.name}:{name}"


def _needs(job: dict) -> set[str]:
    raw = job.get("needs")
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {raw}
    return set(raw)


def _step_ranges(lines: list[str]) -> list[tuple[str, int, int]]:
    headers: list[tuple[str, int, int]] = []
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("- name: "):
            headers.append((stripped.removeprefix("- name: "), number, len(line) - len(line.lstrip())))
    ranges: list[tuple[str, int, int]] = []
    for name, start, indent in headers:
        end = len(lines)
        for number in range(start + 1, len(lines) + 1):
            line = lines[number - 1]
            if not line.strip():
                continue
            if len(line) - len(line.lstrip()) <= indent and line.lstrip().startswith("- "):
                end = number - 1
                break
        ranges.append((name, start, end))
    return ranges


_REFUSE_PUBLICATION = "Refuse publication unless dispatched from main"
_INSTALLED_GATE = "Require installed runtime tests at the release PR head"
_TRUSTED_GATE = "release-tools/scripts/release/check_installed_tests.py"
_GATE_MISSING = "cannot read scripts/release/check_installed_tests.py from the workflow revision"
_GATE_NO_FALLBACK = "refusing to fall back to the tag checkout"
_PUBLISHING_JOBS = ("release", "image", "publish", "promote")
_PUBLISH_TOKENS = ("gh release", "push=true", "publish-index", "imagetools create")
_PUBLISH_STEPS = Path(__file__).resolve().parent / "fixtures" / "release_main_dispatch_publish_steps.json"
_GATE_SCRIPT = re.compile(r"(?:release-tools/)?scripts/release/[A-Za-z0-9_.-]+\.py")


def _executed_release_scripts(run: str) -> list[str]:
    assigns = dict(re.findall(r'(?m)^([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"', run))
    found: list[str] = []
    for match in re.finditer(r"\bpython3?\s+(\S+)", run):
        token = match.group(1).strip("'\"")
        if token.startswith("$"):
            name = token[1:]
            if name.startswith("{") and name.endswith("}"):
                name = name[1:-1]
            token = assigns.get(name, "")
        if _GATE_SCRIPT.fullmatch(token):
            found.append(token)
    return found


def _workspace_is_tag(job: dict) -> bool:
    for step in job.get("steps") or []:
        if not str(step.get("uses") or "").startswith("actions/checkout@"):
            continue
        spec = step.get("with") or {}
        if spec.get("path") not in (None, ".", ""):
            continue
        return "workflow_sha" not in str(spec.get("ref") or "")
    return False


def _run_shell(script: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _publish_actions(doc: dict) -> list[tuple[str, dict]]:
    found = []
    for name, job in doc["jobs"].items():
        for step in job.get("steps") or []:
            if step.get("name") == _REFUSE_PUBLICATION:
                continue
            rendered = json.dumps(step)
            if any(token in rendered for token in _PUBLISH_TOKENS):
                found.append((name, step))
    return found


def test_release_workflow_runs_the_check_from_the_workflow_revision() -> None:
    """Both release jobs execute the installed-tests gate from the workflow revision."""
    doc = _workflow(WORKFLOWS / "release.yml")
    for job_name in ("release", "prepare"):
        steps = doc["jobs"][job_name]["steps"]
        gate_at = next(index for index, step in enumerate(steps) if step.get("name") == _INSTALLED_GATE)
        checkout = next(
            step
            for step in steps[:gate_at]
            if str(step.get("uses") or "").startswith("actions/checkout@")
            and (step.get("with") or {}).get("path") == "release-tools"
        )
        assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
        gate = steps[gate_at]
        assert _executed_release_scripts(str(gate.get("run") or "")) == [_TRUSTED_GATE]
        assert _GATE_MISSING in gate["run"] and _GATE_NO_FALLBACK in gate["run"]
        assert "if" not in gate and "continue-on-error" not in gate


def test_steps_before_the_wheel_build_do_not_run_a_script_from_the_tag_checkout() -> None:
    """No release job executes a release-gate script from the tag working tree."""
    doc = _workflow(WORKFLOWS / "release.yml")
    classify_checkout = doc["jobs"]["classify"]["steps"][0]["with"]
    assert classify_checkout["ref"] == "${{ github.workflow_sha }}"
    assert "TAG" not in classify_checkout["ref"]
    assert "inputs.tag" not in classify_checkout["ref"]
    release = doc["jobs"]["release"]
    assert release["steps"][0]["with"]["ref"] == "${{ env.TAG }}"
    for job_name, job in doc["jobs"].items():
        if not _workspace_is_tag(job):
            continue
        for step in job["steps"]:
            for path in _executed_release_scripts(str(step.get("run") or "")):
                assert path.startswith("release-tools/"), f"{job_name}:{step.get('name')}:{path}"
    whole = "\n".join(str(step.get("run") or "") for step in release["steps"])
    assert "image_release.py" not in whole


def test_a_tag_push_does_not_publish() -> None:
    doc = _workflow(WORKFLOWS / "release.yml")
    for job_name in _PUBLISHING_JOBS:
        steps = doc["jobs"][job_name]["steps"]
        guard_at = next(index for index, step in enumerate(steps) if step.get("name") == _REFUSE_PUBLICATION)
        for index, step in enumerate(steps):
            rendered = json.dumps(step)
            if any(token in rendered for token in _PUBLISH_TOKENS):
                assert guard_at < index, job_name
        guard = steps[guard_at]["run"]
        refused = _run_shell(guard, EVENT_NAME="push", REF="refs/tags/v2.15.68")
        assert refused.returncode != 0, job_name
        assert "only a workflow_dispatch on main may publish a release" in refused.stdout
        assert "verifies and reports only" in refused.stdout
        other_branch = _run_shell(guard, EVENT_NAME="workflow_dispatch", REF="refs/heads/feature")
        assert other_branch.returncode != 0, job_name
        allowed = _run_shell(guard, EVENT_NAME="workflow_dispatch", REF="refs/heads/main")
        assert allowed.returncode == 0, allowed.stdout


@pytest.mark.parametrize("job_name", ("image", "publish", "promote"))
def test_image_release_jobs_require_main_dispatch(job_name: str) -> None:
    job = _workflow(WORKFLOWS / "release.yml")["jobs"][job_name]
    clauses = job["if"].split(" && ")
    assert "github.event_name == 'workflow_dispatch'" in clauses
    assert "github.ref == 'refs/heads/main'" in clauses
    assert job["steps"][0]["name"] == _REFUSE_PUBLICATION


def _release_job_matches(job: dict, context: dict[str, str]) -> bool:
    # Evaluate the comparisons, always(), and boolean operators used by these jobs.
    expression = job.get("if", "true").replace("always()", "true")

    def comparison(match: re.Match[str]) -> str:
        path, operator, expected = match.groups()
        equal = context[path] == expected
        return str(equal if operator == "==" else not equal).lower()

    expression = re.sub(r"([\w.-]+) (==|!=) '([^']+)'", comparison, expression)

    def group_matches(group: str) -> bool:
        terms = [branch.split(" && ") for branch in group.split(" || ")]
        assert all(term in {"true", "false"} for branch in terms for term in branch), group
        return any(all(term == "true" for term in branch) for branch in terms)

    expression = re.sub(r"\(([^()]*)\)", lambda m: str(group_matches(m[1])).lower(), expression)
    return group_matches(expression)


@pytest.mark.parametrize("action", ("build", "reuse"))
def test_a_tag_push_runs_verification_and_skips_image_release_publication(action: str) -> None:
    jobs = _workflow(WORKFLOWS / "release.yml")["jobs"]
    reuse_result = "success" if action == "reuse" else "skipped"
    context = {
        "github.event_name": "push",
        "github.ref": "refs/tags/v2.15.68",
        "needs.classify.result": "success",
        "needs.classify.outputs.image_release": "true",
        "needs.decide.result": "success",
        "needs.decide.outputs.action": action,
        "needs.prepare.result": "success",
        "needs.image.result": "skipped",
        "needs.image-reuse.result": reuse_result,
        "needs.image-plan.result": reuse_result,
        "needs.image-plan.outputs.promote": "move",
        "needs.publish.result": "skipped",
    }
    for job_name in ("classify", "decide", "prepare"):
        assert _release_job_matches(jobs[job_name], context), job_name
    skipped = {name for name in _PUBLISHING_JOBS[1:] if not _release_job_matches(jobs[name], context)}
    assert skipped == {"image", "publish", "promote"}


def test_release_publication_refusal_steps_are_unchanged() -> None:
    jobs = _workflow(WORKFLOWS / "release.yml")["jobs"]
    guard = {
        "name": _REFUSE_PUBLICATION,
        "env": {"EVENT_NAME": "${{ github.event_name }}", "REF": "${{ github.ref }}"},
        "run": (
            'set -euo pipefail\n'
            'if [ "$EVENT_NAME" = "workflow_dispatch" ] && [ "$REF" = "refs/heads/main" ]; then\n'
            '  exit 0\n'
            'fi\n'
            'echo "::error::only a workflow_dispatch on main may publish a release; '
            'this run verifies and reports only ($EVENT_NAME on $REF)"\n'
            'exit 1\n'
        ),
    }
    assert [
        (name, step)
        for name, job in jobs.items()
        for step in job.get("steps", [])
        if step.get("name") == _REFUSE_PUBLICATION
    ] == [(name, guard) for name in _PUBLISHING_JOBS]


def test_a_main_dispatch_publishes_the_same_steps() -> None:
    doc = _workflow(WORKFLOWS / "release.yml")
    for job_name in _PUBLISHING_JOBS:
        guard = next(
            step for step in doc["jobs"][job_name]["steps"] if step.get("name") == _REFUSE_PUBLICATION
        )
        allowed = _run_shell(guard["run"], EVENT_NAME="workflow_dispatch", REF="refs/heads/main")
        assert allowed.returncode == 0, f"{job_name}:{allowed.stdout}"
    expected = [
        (item["job"], item["step"])
        for item in json.loads(_PUBLISH_STEPS.read_text(encoding="utf-8"))
    ]
    assert _publish_actions(doc) == expected


def test_unreadable_installed_gate_fails_without_fallback(tmp_path: Path) -> None:
    doc = _workflow(WORKFLOWS / "release.yml")
    for job_name in ("release", "prepare"):
        gate = next(
            step for step in doc["jobs"][job_name]["steps"] if step.get("name") == _INSTALLED_GATE
        )
        root = tmp_path / job_name
        decoy = root / "scripts" / "release" / "check_installed_tests.py"
        decoy.parent.mkdir(parents=True)
        decoy.write_text("from pathlib import Path\nPath('decoy-ran').write_text('yes')\n", encoding="utf-8")
        result = subprocess.run(
            ["bash", "-c", gate["run"]],
            cwd=root,
            env={
                **os.environ,
                "WORKFLOW_SHA": "abc123",
                "GITHUB_REPOSITORY": "foolzzz/looper",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode != 0, job_name
        assert _GATE_MISSING in result.stdout
        assert "abc123" in result.stdout
        assert _GATE_NO_FALLBACK in result.stdout
        assert not (root / "decoy-ran").exists()


def test_wheel_only_path_matches_the_previous_release_job() -> None:
    """The wheel job keeps the pre-image steps. Classification is the extra job."""
    doc = _workflow(WORKFLOWS / "release.yml")
    release = doc["jobs"]["release"]
    assert release["name"] == "Build, verify and publish"
    assert release["runs-on"] == "ubuntu-latest"
    assert release["timeout-minutes"] == 30
    assert release["permissions"] == {
        "contents": "write",
        "actions": "read",
        "pull-requests": "read",
    }
    assert release["concurrency"] == {
        "group": "release-${{ inputs.tag || github.ref_name }}",
        "cancel-in-progress": False,
    }
    assert "ghcr-looper-image" not in json.dumps(release["concurrency"])
    assert release["env"]["TAG"] == "${{ inputs.tag || github.ref_name }}"
    assert release["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert release["services"]["postgres"]["image"] == "postgres:16"
    assert [step.get("name") for step in release["steps"]] == [
        None,
        "Checkout the workflow revision",
        None,
        None,
        "Install uv",
        "Check the tag",
        "Require installed runtime tests at the release PR head",
        "Check the release body",
        "Build the dashboard",
        "Check that the installed wheel runs looper serve",
        "Build the wheel",
        "Refuse publication unless dispatched from main",
        "Publish the release",
    ]
    assert release["steps"][10]["run"] == "uv build --wheel --out-dir dist"
    assert 'gh release edit "$TAG" --draft=false --latest' in release["steps"][12]["run"]
    assert "upload-artifact" not in json.dumps(release)
    assert "outputs" not in release
    assert doc["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}
    assert "concurrency" not in doc
    assert "needs.classify.outputs.image_release == 'false'" in release["if"]
    assert _needs(release) == {"classify"}


def test_wheel_only_jobs_cannot_hold_packages_write() -> None:
    doc = _workflow(WORKFLOWS / "release.yml")
    for name, job in doc["jobs"].items():
        condition = str(job.get("if", ""))
        on_wheel_path = "image_release == 'true'" not in condition
        granted = _grants_packages_write(_effective_permissions(doc, job))
        if on_wheel_path:
            assert not granted, name
        if granted:
            assert name in {"image", "promote"}, name
    assert doc["jobs"]["release"]["permissions"] == {
        "contents": "write",
        "actions": "read",
        "pull-requests": "read",
    }
    assert doc["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert doc["jobs"]["decide"]["permissions"].get("packages") != "write"


def test_publication_is_decided_before_a_rebuild() -> None:
    release = _workflow(WORKFLOWS / "release.yml")
    decide = release["jobs"]["decide"]
    assert _needs(decide) == {"classify"}
    assert "decide-publication" in decide["steps"][-1]["run"]
    assert "image_release == 'true'" in decide["if"]
    image = release["jobs"]["image"]
    assert "decide" in _needs(image)
    assert "prepare" in _needs(image)
    for step in image["steps"]:
        if step.get("id") in {"push_amd64", "push_arm64", "publish_index"}:
            assert step["if"] == "needs.decide.outputs.action == 'build'"
    bootstrap = _workflow(WORKFLOWS / "docker-bootstrap.yml")
    assert "decide-publication" in json.dumps(bootstrap["jobs"]["decide"])
    assert bootstrap["jobs"]["build"]["if"] == "needs.decide.outputs.action == 'build'"
    assert _needs(bootstrap["jobs"]["build"]) == {"guard", "decide"}
    push = next(
        step
        for step in bootstrap["jobs"]["push"]["steps"]
        if step.get("name") == "Push the index by digest"
    )
    assert push["if"] == "needs.decide.outputs.action == 'build'"
    assert "decide" in _needs(bootstrap["jobs"]["push"])
    release_text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    bootstrap_text = (WORKFLOWS / "docker-bootstrap.yml").read_text(encoding="utf-8")
    assert "actions/cache" not in release_text
    assert "actions/cache" not in bootstrap_text
    assert "fetch-record" in release_text
    assert "fetch-record" in bootstrap_text
    assert "--workflow .github/workflows/release.yml" in release_text
    assert "--workflow .github/workflows/docker-bootstrap.yml" in bootstrap_text
    assert "--event push" in release_text
    assert "--event workflow_dispatch" in release_text
    assert "--revision" in release_text
    assert "confirm-publication" in release_text
    assert "confirm-publication" in bootstrap_text
    assert "looper-image-digest-" in release_text
    assert "looper-bootstrap-digest-" in bootstrap_text


def test_version_tag_is_assigned_only_after_the_accepted_digests_bind() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    doc = _workflow(WORKFLOWS / "release.yml")
    steps = doc["jobs"]["image"]["steps"]
    names = [step.get("name") for step in steps]
    bind_at = names.index("Bind the index to the accepted platform digests")
    tag_at = names.index("Point the version tag at the accepted index")
    assert bind_at < tag_at
    assert steps[tag_at]["if"] == "needs.decide.outputs.action == 'build'"
    assert "always()" not in steps[tag_at]["if"]
    assert "publish-index" in steps[tag_at]["run"]
    assert "platforms: linux/amd64,linux/arm64" not in text
    assert "push-by-digest=true" in text


def test_release_manual_names_the_wheel_only_skips_and_the_failed_push_log() -> None:
    text = (ROOT / "docs" / "releases" / "README.md").read_text(encoding="utf-8")
    assert "skip the Docker wheel export" in text
    assert "skip the image gate" in text
    assert "A failed push prints that settings path" in text
    assert "push-failure" in (WORKFLOWS / "release.yml").read_text(encoding="utf-8")


def test_bootstrap_build_job_has_read_only_contents() -> None:
    doc = _workflow(WORKFLOWS / "docker-bootstrap.yml")
    assert set(_triggers(doc)) == {"workflow_dispatch"}
    assert doc["concurrency"]["group"] == "ghcr-looper-image"
    assert doc["jobs"]["guard"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["decide"]["permissions"].get("packages") != "write"
    assert doc["jobs"]["push"]["permissions"] == {
        "contents": "read",
        "packages": "write",
        "actions": "write",
    }
    assert "action != 'reuse'" in doc["jobs"]["push"]["if"]
    assert "always()" in doc["jobs"]["push"]["if"]
    assert doc["jobs"]["reuse"]["permissions"] == {
        "contents": "read",
        "packages": "read",
        "actions": "read",
    }
    assert "action == 'reuse'" in doc["jobs"]["reuse"]["if"]
    assert "confirm-publication" in json.dumps(doc["jobs"]["reuse"]["steps"])
    text = (WORKFLOWS / "docker-bootstrap.yml").read_text(encoding="utf-8")
    assert "pull_request:" not in text
    assert "admin-instructions" in text
    assert "provenance: mode=min" in text


def test_release_image_gate_uses_the_shared_lock_and_the_upgrade_script() -> None:
    path = WORKFLOWS / "release.yml"
    doc = _workflow(path)
    text = path.read_text(encoding="utf-8")
    assert doc["permissions"] == {"contents": "read", "actions": "read", "pull-requests": "read"}
    assert "concurrency" not in doc
    assert set(doc["jobs"]) == {
        "classify",
        "release",
        "decide",
        "prepare",
        "image",
        "image-reuse",
        "image-plan",
        "publish",
        "promote",
        "promote-keep",
    }
    for name in ("image", "image-reuse", "image-plan", "publish", "promote", "promote-keep"):
        assert doc["jobs"][name]["concurrency"]["group"] == "ghcr-looper-image"
        assert doc["jobs"][name]["concurrency"]["cancel-in-progress"] is False
    assert doc["jobs"]["release"]["concurrency"]["group"] == "release-${{ inputs.tag || github.ref_name }}"
    assert doc["jobs"]["prepare"]["permissions"] == {
        "contents": "read",
        "actions": "read",
        "pull-requests": "read",
    }
    assert doc["jobs"]["image"]["permissions"] == {
        "contents": "read",
        "packages": "write",
        "actions": "write",
    }
    assert "action == 'build'" in doc["jobs"]["image"]["if"]
    assert "action == 'reattach'" in doc["jobs"]["image"]["if"]
    assert doc["jobs"]["image-reuse"]["permissions"] == {
        "contents": "read",
        "packages": "read",
        "actions": "read",
    }
    assert "action == 'reuse'" in doc["jobs"]["image-reuse"]["if"]
    assert doc["jobs"]["publish"]["permissions"] == {"contents": "write"}
    assert doc["jobs"]["promote"]["permissions"] == {"contents": "read", "packages": "write"}
    assert "promote == 'move'" in doc["jobs"]["promote"]["if"]
    assert doc["jobs"]["promote-keep"]["permissions"] == {"contents": "read", "packages": "read"}
    assert "promote == 'keep'" in doc["jobs"]["promote-keep"]["if"]
    assert "always()" in doc["jobs"]["publish"]["if"]
    assert "always()" in doc["jobs"]["promote"]["if"]
    assert "always()" in doc["jobs"]["promote-keep"]["if"]
    image_bind = next(
        step
        for step in doc["jobs"]["image"]["steps"]
        if step.get("name") == "Bind the recorded index before reusing it"
    )
    assert image_bind["if"] == "needs.decide.outputs.action != 'build'"
    assert "if [ -f" not in image_bind["run"]
    assert "[ -f recorded-image/publication.json ]" in image_bind["run"]
    reuse_bind = next(
        step
        for step in doc["jobs"]["image-reuse"]["steps"]
        if step.get("name") == "Bind the recorded index before reusing it"
    )
    assert "if" not in reuse_bind
    assert "if [ -f" not in reuse_bind["run"]
    assert "[ -f recorded-image/publication.json ]" in reuse_bind["run"]
    for job_name in ("image", "image-reuse"):
        assert any("confirm-publication" in str(step.get("run", "")) for step in doc["jobs"][job_name]["steps"])
    decide_resolve = next(
        step
        for step in doc["jobs"]["decide"]["steps"]
        if step.get("name") == "Resolve the tagged revision"
    )
    assert "git fetch" not in decide_resolve["run"]
    assert "gh api" in decide_resolve["run"]
    assert "release-tools/docker/acceptance/upgrade.sh" in text
    assert '--previous-image "$PREVIOUS_IMAGE"' in text
    assert "--candidate-image looper:candidate" in text
    serve_script = (ROOT / "docker/acceptance/serve.py").read_text(encoding="utf-8")
    assert 'LOOPER_DEFAULT_COORDINATOR_MODE' in serve_script
    assert '"planner"' in serve_script
    assert "provenance: mode=min" in text
    assert "id-token" not in text
    anonymous = next(
        step
        for step in doc["jobs"]["image"]["steps"]
        if step.get("name") == "Pull the version index without logging in"
    )
    assert anonymous["env"]["GH_TOKEN"] == ""
    assert anonymous["env"]["GITHUB_TOKEN"] == ""
    publish_if = doc["jobs"]["publish"]["if"]
    assert "needs.image.result == 'success'" in publish_if
    assert "skipped" not in publish_if
    image_if = doc["jobs"]["image"]["if"]
    assert "needs.prepare.result == 'success'" in image_if
    assert "needs.classify.outputs.image_release == 'true'" in image_if


def test_fetch_record_callers_pass_full_refs() -> None:
    release = _workflow(WORKFLOWS / "release.yml")
    bootstrap = _workflow(WORKFLOWS / "docker-bootstrap.yml")
    release_calls = []
    bootstrap_calls = []
    for job in release["jobs"].values():
        for step in job["steps"]:
            run = str(step.get("run") or "")
            if "fetch-record" in run:
                release_calls.append(run)
    for job in bootstrap["jobs"].values():
        for step in job["steps"]:
            run = str(step.get("run") or "")
            if "fetch-record" in run:
                bootstrap_calls.append(run)
    assert len(release_calls) == 3
    assert len(bootstrap_calls) == 3
    for run in release_calls:
        assert '--ref "refs/tags/${TAG}"' in run
        assert "--dispatch-ref" in run
        assert "github.ref_name" not in run
    record_runs = [
        str(step.get("run") or "")
        for job in release["jobs"].values()
        for step in job.get("steps", [])
        if "execution_ref" in str(step.get("run") or "")
    ]
    assert len(record_runs) == 1
    assert "GITHUB_REF" in record_runs[0]
    assert "GITHUB_SHA" in record_runs[0]
    assert "execution_sha" in record_runs[0]
    bootstrap_records = [
        str(step.get("run") or "")
        for job in bootstrap["jobs"].values()
        for step in job.get("steps", [])
        if "execution_ref" in str(step.get("run") or "")
    ]
    assert len(bootstrap_records) == 1
    assert "execution_sha" in bootstrap_records[0]
    assert "GITHUB_SHA" in bootstrap_records[0]
    for run in bootstrap_calls:
        assert '--ref "${{ github.ref }}"' in run
        assert "github.ref_name" not in run


def test_the_initial_plan_comes_from_the_read_only_job() -> None:
    """Build, reattach and reuse all take the first move/keep plan from one read-only job."""
    doc = _workflow(WORKFLOWS / "release.yml")
    plan = doc["jobs"]["image-plan"]
    assert plan["permissions"] == {"contents": "read", "packages": "read"}
    assert _needs(plan) == {"classify", "image", "image-reuse"}
    assert "needs.image.result == 'success'" in plan["if"]
    assert "needs.image-reuse.result == 'success'" in plan["if"]
    assert [step.get("id") for step in plan["steps"] if "decide-latest" in str(step.get("run", ""))] == [
        "promote_plan"
    ]
    assert plan["outputs"]["promote"] == "${{ steps.promote_plan.outputs.promote }}"
    for path in ("image", "image-reuse"):
        job = doc["jobs"][path]
        assert "promote" not in job.get("outputs", {})
        assert "decide-latest" not in json.dumps(job.get("steps", []))
    assert "needs.decide.outputs.action == 'build'" in doc["jobs"]["image"]["if"]
    assert "needs.decide.outputs.action == 'reattach'" in doc["jobs"]["image"]["if"]
    assert "needs.decide.outputs.action == 'reuse'" in doc["jobs"]["image-reuse"]["if"]
    promote = doc["jobs"]["promote"]
    assert _needs(promote) == {"classify", "image-plan", "publish"}
    assert "needs.image-plan.outputs.promote == 'move'" in promote["if"]
    assert "needs.image.outputs" not in promote["if"]
    assert "needs.image-reuse.outputs" not in promote["if"]
    keep = doc["jobs"]["promote-keep"]
    assert "needs.image-plan.outputs.promote == 'keep'" in keep["if"]
    assert "needs.image.outputs" not in keep["if"]
    assert "needs.image-reuse.outputs" not in keep["if"]
    assert doc["jobs"]["publish"]["env"]["PROMOTE"] == "${{ needs.image-plan.outputs.promote }}"
    for name, job in doc["jobs"].items():
        permissions = job.get("permissions")
        if _grants_packages_write(permissions):
            assert "promote" not in job.get("outputs", {}), name
            rendered = json.dumps(job.get("outputs", {}))
            assert "move" not in rendered and "keep" not in rendered, name


def test_promote_rechecks_the_registry_before_logging_in() -> None:
    """Promote logs in only after a fresh read still says to move."""
    doc = _workflow(WORKFLOWS / "release.yml")
    promote = doc["jobs"]["promote"]
    assert promote["permissions"] == {"contents": "read", "packages": "write"}
    assert "needs.image-plan.outputs.promote == 'move'" in promote["if"]
    keep = doc["jobs"]["promote-keep"]
    assert keep["permissions"] == {"contents": "read", "packages": "read"}
    assert "needs.image-plan.outputs.promote == 'keep'" in keep["if"]
    steps = promote["steps"]
    assert steps[0]["name"] == "Refuse publication unless dispatched from main"
    checkout = next(step for step in steps if str(step.get("uses") or "").startswith("actions/checkout@"))
    assert checkout["uses"] == "actions/checkout@v7"
    assert checkout["with"] == {
        "ref": "${{ github.workflow_sha }}",
        "fetch-depth": 1,
        "persist-credentials": False,
    }
    read_at = next(index for index, step in enumerate(steps) if "fetch-state" in str(step.get("run", "")))
    recheck_at = next(index for index, step in enumerate(steps) if step.get("id") == "recheck")
    login_at = next(
        index for index, step in enumerate(steps) if str(step.get("uses", "")).startswith("docker/login-action")
    )
    assert read_at < recheck_at < login_at
    assert "decide-latest" in steps[recheck_at]["run"]
    assert steps[login_at]["if"] == "steps.recheck.outputs.promote == 'move'"
    move = next(step for step in steps if step.get("name") == "Promote latest")
    assert move["if"] == "steps.recheck.outputs.promote == 'move'"
    for step in steps[:login_at]:
        assert not str(step.get("uses", "")).startswith("docker/login-action")


def test_ghcr_latest_tag_is_only_in_the_promote_step() -> None:
    allowed = {"Publish the release", "Publish the GitHub release", "Promote latest"}
    for path in sorted(WORKFLOWS.glob("*.yml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        hits = [number for number, line in enumerate(lines, 1) if LATEST_RE.search(line)]
        ghcr_hits = [number for number, line in enumerate(lines, 1) if ":latest" in line]
        if path.name != "release.yml":
            assert hits == [], f"{path.name}:{hits}"
            assert ghcr_hits == [], f"{path.name}:{ghcr_hits}"
            continue
        ranges = _step_ranges(lines)
        allowed_lines = {
            number
            for name, start, end in ranges
            if name in allowed
            for number in range(start, end + 1)
        }
        promote_lines = {
            number
            for name, start, end in ranges
            if name == "Promote latest"
            for number in range(start, end + 1)
        }
        assert hits, "the mutable tag still has to be named"
        assert set(hits) <= allowed_lines, set(hits) - allowed_lines
        assert ghcr_hits and set(ghcr_hits) <= promote_lines
        for job_name, job in _workflow(path)["jobs"].items():
            if job_name == "promote":
                assert ":latest" in json.dumps(job)
            else:
                assert ":latest" not in json.dumps(job), job_name


def test_dependabot_docker_limit_is_the_only_change() -> None:
    text = DEPENDABOT.read_text(encoding="utf-8")
    assert text.startswith(DEPENDABOT_PREFIX)
    doc = yaml.safe_load(text)
    ecosystems = [item["package-ecosystem"] for item in doc["updates"]]
    assert ecosystems == ["pip", "npm", "github-actions", "docker"]
    for item in doc["updates"]:
        limit = item["open-pull-requests-limit"]
        if item["package-ecosystem"] == "docker":
            assert limit == 1
            assert item["directory"] == "/"
            assert item["schedule"]["interval"] == "weekly"
            assert "groups" not in item
        else:
            assert limit == 0


def test_release_fragment_records_the_image_and_the_dependabot_limit() -> None:
    fragment = ROOT / "changes" / "docker-release.md"
    if fragment.exists():
        text = fragment.read_text(encoding="utf-8")
    else:
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        section_match = re.search(
            r"^## \[2\.15\.66\].*?\n(?P<body>.*?)(?=^## \[|\Z)",
            changelog,
            re.MULTILINE | re.DOTALL,
        )
        assert section_match is not None, "2.15.66"
        body = section_match.group("body")
        # The fragment was consumed by the 2.15.66 release, so later version numbers cannot locate it; subsection membership replaces the fragment's startswith("### Added").
        headings = list(re.finditer(r"^### (?P<name>.+)\n", body, re.MULTILINE))
        subsections = {
            match.group("name"): body[
                match.end() : headings[index + 1].start() if index + 1 < len(headings) else len(body)
            ]
            for index, match in enumerate(headings)
        }
        assert len(subsections) == len(headings), [m.group("name") for m in headings]
        added = subsections.get("Added")
        changed = subsections.get("Changed")
        assert added is not None, "2.15.66"
        assert changed is not None, "2.15.66"
        assert "anonymous-pull gate" in added
        assert "bootstrap-" in added
        assert "at most one weekly pull request" in changed
        return
    assert text.startswith("### Added\n")
    assert "\n### Changed\n" in text
    assert "anonymous-pull gate" in text
    assert "bootstrap-" in text
    assert "at most one weekly pull request" in text
