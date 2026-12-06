"""GHCR release selection, the bootstrap guard, and the workflow permission gates."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path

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
PROMOTE_STEP = "Promote latest and publish the release"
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

    def send(self, method: str, url: str, headers) -> image_release.HttpResult:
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


def _platform(digest: str, architecture: str, *, attestation: bool = False) -> dict:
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
        item["annotations"] = {"vnd.docker.reference.type": "attestation-manifest"}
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
    assert baseline.first_image_version == (2, 15, 64)
    assert baseline.wheel_version == (2, 15, 62)
    assert baseline.sha256 == "19f833aa7b73687c2d0ac317cc7be3db069f85043e2575f7fc1bf09473c64d90"
    assert baseline.url.endswith("/v2.15.62/looper-2.15.62-py3-none-any.whl")


def test_versions_before_the_first_image_stay_wheel_only() -> None:
    assert image_release.image_release_enabled((2, 15, 63)) is False
    assert image_release.image_release_enabled((2, 15, 64)) is True
    assert image_release.baseline_source_for((2, 15, 63)) == "none"
    assert image_release.baseline_source_for((2, 15, 64)) == "wheel"
    assert image_release.baseline_source_for((2, 15, 65)) == "ghcr"
    chosen = _select("2.15.63", _state(tags=[("v2.15.62", DIGEST_A)], releases=[((2, 15, 62), False, False)]))
    assert chosen.source == "none"


def test_counterexample_formal_predecessor_rejects_a_wheel_baseline() -> None:
    state = _state(
        tags=[("v2.15.63", DIGEST_A), ("latest", DIGEST_A)],
        releases=[((2, 15, 62), False, False), ((2, 15, 63), False, False)],
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.64", state, "wheel")
    assert caught.value.kind == "predecessor"
    assert "baseline source is still the wheel" in str(caught.value)


def test_counterexample_bootstrap_tag_is_not_the_first_image_predecessor() -> None:
    assert image_release.excludes_bootstrap("bootstrap-1001") is True
    assert image_release.accepted_predecessor_version("bootstrap-v2.15.63", (2, 15, 64)) is None
    state = _state(
        tags=[
            ("bootstrap-1001", DIGEST_A),
            ("bootstrap-v2.15.63", DIGEST_B),
            ("latest", DIGEST_A),
            ("v2.15.64", DIGEST_C),
        ],
        releases=[
            ((2, 15, 62), False, False),
            ((2, 15, 63), True, False),
            ((2, 15, 63), False, True),
        ],
    )
    chosen = _select("2.15.64", state)
    assert chosen.source == "wheel"
    assert chosen.wheel_version == "2.15.62"
    assert chosen.wheel_sha256 == _baseline().sha256


def test_a_newer_public_release_below_the_first_image_rejects_the_locked_wheel() -> None:
    state = _state(releases=[((2, 15, 62), False, False), ((2, 15, 63), False, False)])
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.64", state)
    assert caught.value.kind == "predecessor"
    assert "2.15.63" in str(caught.value)


def test_counterexample_predecessor_query_failure_blocks() -> None:
    for kind in ("query", "permission", "network", "auth"):
        state = _state(error_kind=kind, error_message=f"{kind} failed", visibility=None)
        for candidate in ("2.15.64", "2.15.65"):
            with pytest.raises(image_release.ReleaseFailure) as caught:
                _select(candidate, state)
            assert caught.value.kind == kind


def test_later_image_releases_use_the_previous_formal_digest() -> None:
    state = _state(
        tags=[
            ("v2.15.64", DIGEST_A),
            ("bootstrap-9", DIGEST_B),
            ("latest", DIGEST_A),
            ("v2.15.65", DIGEST_C),
        ],
        releases=[((2, 15, 62), False, False), ((2, 15, 64), False, False)],
    )
    chosen = _select("2.15.65", state)
    assert chosen.source == "ghcr"
    assert chosen.digest == DIGEST_A
    assert chosen.wheel_version == "2.15.64"
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.65", state, "wheel")
    assert caught.value.kind == "predecessor"


def test_a_published_image_release_missing_its_tag_blocks() -> None:
    state = _state(
        tags=[("v2.15.64", DIGEST_A)],
        releases=[((2, 15, 64), False, False), ((2, 15, 65), False, False)],
    )
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.66", state)
    assert "v2.15.65" in str(caught.value)


def test_the_first_image_refuses_a_ghcr_source_when_no_formal_tag_exists() -> None:
    state = _state(tags=[("bootstrap-1", DIGEST_A)], releases=[((2, 15, 62), False, False)])
    with pytest.raises(image_release.ReleaseFailure) as caught:
        _select("2.15.64", state, "ghcr")
    assert "locked wheel baseline" in str(caught.value)


def test_counterexample_latest_never_moves_back() -> None:
    tags = (
        image_release.ImageTag("v2.15.65", DIGEST_A),
        image_release.ImageTag("latest", DIGEST_A),
        image_release.ImageTag("bootstrap-4", DIGEST_B),
    )
    assert image_release.promotion_for((2, 15, 64), tags) == "keep"
    assert image_release.promotion_for((2, 15, 65), tags) == "move"
    assert image_release.promotion_for((2, 15, 66), tags) == "move"
    unknown = (image_release.ImageTag("latest", DIGEST_B), image_release.ImageTag("v2.15.65", DIGEST_A))
    assert image_release.promotion_for((2, 15, 66), unknown) == "keep"
    assert image_release.promotion_for((2, 15, 64), ()) == "move"


def test_counterexample_version_tag_pointing_elsewhere_is_refused() -> None:
    assert image_release.tag_plan(existing_digest=None, built_digest=DIGEST_A) == "create"
    assert image_release.tag_plan(existing_digest=DIGEST_A, built_digest=DIGEST_A) == "reuse"
    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.tag_plan(existing_digest=DIGEST_A, built_digest=DIGEST_B)
    assert caught.value.kind == "digest"
    assert "another digest" in str(caught.value)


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
        return _http(200, index, {"docker-content-digest": DIGEST_A})

    with pytest.raises(image_release.ReleaseFailure) as caught:
        image_release.anonymous_pull(
            reference="v2.15.64",
            expected_index_digest=index_digest,
            transport=ScriptedTransport(respond),
        )
    assert caught.value.kind == "digest"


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


def test_fetch_state_refuses_a_pagination_link_outside_the_api() -> None:
    def respond(_method: str, url: str, _headers: dict[str, str]) -> image_release.HttpResult:
        if url.endswith("/packages/container/looper"):
            return _http(200, {"visibility": "public", "repository": {"full_name": "foolzzz/looper"}})
        if "/versions" in url:
            return _http(200, [], {"link": '<https://evil.example/versions?page=2>; rel="next"'})
        return _http(200, [])

    state = image_release.fetch_state(ScriptedTransport(respond), "token")
    assert state.error_kind == "query"
    assert "pagination" in state.error_message


def test_release_notes_gain_image_sentences_only_at_the_first_image() -> None:
    assert image_release.release_note_errors("no image text", "2.15.63") == []
    errors = image_release.release_note_errors("notes", "2.15.64")
    assert any("docker pull ghcr.io/foolzzz/looper:v2.15.64" in item for item in errors)
    assert any(image_release.MOVABLE_LATEST_SENTENCE in item for item in errors)
    assert any(image_release.PERMANENTLY_PUBLIC_SENTENCE in item for item in errors)
    later = image_release.release_note_errors(
        "docker pull ghcr.io/foolzzz/looper:v2.15.65\nThe latest tag is movable.\n",
        "2.15.65",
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
                    assert name in {"image", "publish"}, f"{path.name}:{name}"
            elif dispatch_only:
                if granted:
                    assert name == "push", f"{path.name}:{name}"
            else:
                assert not granted, f"{path.name}:{name}"


def test_bootstrap_build_job_has_read_only_contents() -> None:
    doc = _workflow(WORKFLOWS / "docker-bootstrap.yml")
    assert set(_triggers(doc)) == {"workflow_dispatch"}
    assert doc["concurrency"]["group"] == "ghcr-looper-image"
    assert doc["jobs"]["guard"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["push"]["permissions"] == {"contents": "read", "packages": "write"}
    text = (WORKFLOWS / "docker-bootstrap.yml").read_text(encoding="utf-8")
    assert "pull_request:" not in text
    assert "admin-instructions" in text
    assert "provenance: mode=min" in text


def test_release_image_gate_uses_the_shared_lock_and_the_upgrade_script() -> None:
    path = WORKFLOWS / "release.yml"
    doc = _workflow(path)
    text = path.read_text(encoding="utf-8")
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"]["group"] == "ghcr-looper-image"
    assert set(doc["jobs"]) == {"prepare", "image", "publish"}
    assert doc["jobs"]["prepare"]["permissions"] == {"contents": "read"}
    assert doc["jobs"]["image"]["permissions"] == {"contents": "read", "packages": "write"}
    assert doc["jobs"]["publish"]["permissions"] == {"contents": "write", "packages": "write"}
    assert "docker/acceptance/upgrade.sh" in text
    assert '--previous-image "$PREVIOUS_IMAGE"' in text
    assert "--candidate-image looper:candidate" in text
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
    assert "needs.image.result == 'skipped'" in publish_if


def test_latest_is_only_in_the_publish_promote_step() -> None:
    for path in sorted(WORKFLOWS.glob("*.yml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        hits = [number for number, line in enumerate(lines, 1) if LATEST_RE.search(line)]
        if path.name != "release.yml":
            assert hits == [], f"{path.name}:{hits}"
            continue
        start = next(number for number, line in enumerate(lines, 1) if line.strip() == f"- name: {PROMOTE_STEP}")
        indent = len(lines[start - 1]) - len(lines[start - 1].lstrip())
        end = start
        while end < len(lines):
            line = lines[end]
            if line.strip() and (len(line) - len(line.lstrip())) <= indent and line.lstrip().startswith("- "):
                break
            end += 1
        assert hits, "the promote step must publish the release"
        assert all(start <= number <= end for number in hits), hits
        step = next(
            item
            for item in _workflow(path)["jobs"]["publish"]["steps"]
            if item.get("name") == PROMOTE_STEP
        )
        assert LATEST_RE.search(step["name"])
        assert LATEST_RE.search(step["run"])
        assert _workflow(path)["jobs"]["publish"]["permissions"]["contents"] == "write"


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
    text = (ROOT / "changes" / "docker-release.md").read_text(encoding="utf-8")
    assert text.startswith("### Added\n")
    assert "\n### Changed\n" in text
    assert "anonymous-pull gate" in text
    assert "bootstrap-" in text
    assert "at most one weekly pull request" in text
