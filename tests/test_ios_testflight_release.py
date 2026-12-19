"""Tests for iOS TestFlight GitHub Actions release workflow and ASC provisioning tooling."""

from __future__ import annotations

import base64
import datetime as dt
import importlib.util
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ios-testflight.yml"
PROJECT_YML_PATH = ROOT / "mobile" / "ios" / "project.yml"
ASC_SCRIPT_PATH = ROOT / "mobile" / "ios" / "scripts" / "asc_provisioning.py"
NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load_module("check_phy_workflows", ROOT / "scripts" / "ci" / "check_phy_workflows.py")
asc = _load_module("asc_provisioning", ASC_SCRIPT_PATH)


# --- Workflow security & structural invariants ---------------------------------------------------------------------


def test_ios_testflight_workflow_passes_phy_security_gate() -> None:
    assert checker.violations(ROOT / ".github" / "workflows") == []


def test_ios_testflight_workflow_structure_and_cleanup() -> None:
    doc = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    on_block = doc.get("on", doc.get(True))
    assert set(on_block.keys()) == {"workflow_dispatch"}
    assert set(on_block["workflow_dispatch"]["inputs"].keys()) == {
        "ref",
        "marketing_version",
        "build_number",
        "dry_run",
    }
    assert doc["permissions"] == {"contents": "read"}
    assert doc["concurrency"] == {
        "group": "ios-testflight-release",
        "cancel-in-progress": False,
    }

    job = doc["jobs"]["testflight"]
    assert job["runs-on"] == "macos-15"
    assert job["environment"] == "apple-release"
    assert job["permissions"] == {"contents": "read"}

    steps = job["steps"]
    signing_step = next(s for s in steps if s.get("id") == "signing")
    import_lines = [
        line.strip()
        for line in signing_step["run"].splitlines()
        if line.strip().startswith("security import") and "-f pkcs12" in line
    ]
    assert len(import_lines) == 1
    assert "-t cert" not in import_lines[0]
    assert "AppleWWDRCA-2030.cer" in signing_step["run"]
    assert 'echo "${IDENTITIES}"' not in signing_step["run"]

    cleanup_steps = [s for s in steps if s.get("if") == "always()"]
    assert len(cleanup_steps) == 1
    assert "security delete-keychain" in cleanup_steps[0]["run"]


# --- ASC provisioning unit tests ------------------------------------------------------------------------------------


def test_derive_target_bundle_ids_and_validation() -> None:
    assert asc.derive_target_bundle_ids("com.example.looper") == {
        "LooperApp": "com.example.looper",
        "LooperShareExtension": "com.example.looper.share",
        "LooperWidgetsExtension": "com.example.looper.widgets",
    }
    with pytest.raises(asc.ProvisioningError):
        asc.derive_target_bundle_ids("not a bundle id")


def test_normalize_cert_serial() -> None:
    assert asc.normalize_cert_serial("00:7d:44:bf") == "7D44BF"
    assert asc.normalize_cert_serial("0x000AB12") == "AB12"
    with pytest.raises(asc.ProvisioningError):
        asc.normalize_cert_serial("not-hex")


def test_der_ecdsa_sig_to_raw_handles_padding_and_leading_zero() -> None:
    # r has 33 bytes (0x00 sign pad + 32 bytes), s has 31 bytes (short leading zero stripped)
    r_bytes = b"\x00" + bytes(range(0x80, 0xA0))
    s_bytes = bytes(range(1, 32))
    seq_body = bytes([0x02, len(r_bytes)]) + r_bytes + bytes([0x02, len(s_bytes)]) + s_bytes
    der = bytes([0x30, len(seq_body)]) + seq_body
    raw = asc.der_ecdsa_sig_to_raw(der)
    assert len(raw) == 64
    assert raw[:32] == r_bytes[1:]
    assert raw[32:] == b"\x00" + s_bytes


class _FakeASC:
    def __init__(
        self,
        *,
        certs: list[dict[str, Any]],
        bundle_ids: list[dict[str, Any]],
        profiles: list[dict[str, Any]],
    ) -> None:
        self.certs = certs
        self.bundle_ids = bundle_ids
        self.profiles = list(profiles)
        self.calls: list[tuple[str, str]] = []
        self._next_id = 100

    def __call__(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append((method, path))
        if method == "GET" and path.startswith("/v1/certificates"):
            return {"data": self.certs}
        if method == "GET" and path.startswith("/v1/bundleIds"):
            return {"data": self.bundle_ids}
        if method == "GET" and path.startswith("/v1/profiles"):
            return {"data": self.profiles}
        if method == "DELETE" and path.startswith("/v1/profiles/"):
            pid = path.rsplit("/", 1)[-1]
            self.profiles = [p for p in self.profiles if p["id"] != pid]
            return {}
        if method == "POST" and path == "/v1/profiles":
            assert body is not None
            self._next_id += 1
            attrs = body["data"]["attributes"]
            uuid_str = f"00000000-0000-0000-0000-000000000{self._next_id}"
            created = {
                "id": f"PROF_{self._next_id}",
                "attributes": {
                    "name": attrs["name"],
                    "profileType": attrs["profileType"],
                    "profileState": "ACTIVE",
                    "uuid": uuid_str,
                    "expirationDate": "2027-12-18T00:00:00Z",
                    "profileContent": base64.b64encode(f"PLIST:{attrs['name']}".encode()).decode(),
                },
                "relationships": body["data"]["relationships"],
            }
            self.profiles.append(created)
            return {"data": created}
        raise AssertionError(f"Unexpected call: {method} {path}")


def _sample_bundle_ids(base: str = "dev.looper.ios") -> list[dict[str, Any]]:
    return [
        {"id": "BID_MAIN", "attributes": {"identifier": base}},
        {"id": "BID_SHARE", "attributes": {"identifier": f"{base}.share"}},
        {"id": "BID_WIDGETS", "attributes": {"identifier": f"{base}.widgets"}},
    ]


def _sample_certs() -> list[dict[str, Any]]:
    return [
        {
            "id": "CERT_DIST_1",
            "attributes": {
                "certificateType": "DISTRIBUTION",
                "serialNumber": "7D448BF5EB355408D30F4AD8D42366DB",
            },
        },
        {
            "id": "CERT_DEV_1",
            "attributes": {
                "certificateType": "DEVELOPMENT",
                "serialNumber": "111122223333",
            },
        },
    ]


def test_sync_profiles_reuses_valid_and_recreates_stale_or_missing(tmp_path: Path) -> None:
    existing = [
        {
            "id": "PROF_GOOD",
            "attributes": {
                "name": "Looper CI IOS_APP_STORE dev.looper.ios",
                "profileType": "IOS_APP_STORE",
                "profileState": "ACTIVE",
                "uuid": "11111111-1111-1111-1111-111111111111",
                "expirationDate": "2027-06-01T00:00:00Z",
                "profileContent": base64.b64encode(b"GOOD_PROFILE").decode(),
            },
            "relationships": {
                "bundleId": {"data": {"id": "BID_MAIN"}},
                "certificates": {"data": [{"id": "CERT_DIST_1"}]},
            },
        },
        {
            # Stale managed profile bound to an old certificate -> must be deleted & recreated
            "id": "PROF_STALE_SHARE",
            "attributes": {
                "name": "Looper CI IOS_APP_STORE dev.looper.ios.share",
                "profileType": "IOS_APP_STORE",
                "profileState": "INVALID",
                "uuid": "22222222-2222-2222-2222-222222222222",
                "expirationDate": "2027-06-01T00:00:00Z",
                "profileContent": base64.b64encode(b"STALE").decode(),
            },
            "relationships": {
                "bundleId": {"data": {"id": "BID_SHARE"}},
                "certificates": {"data": [{"id": "CERT_OLD"}]},
            },
        },
    ]
    fake = _FakeASC(certs=_sample_certs(), bundle_ids=_sample_bundle_ids(), profiles=existing)
    profiles_dir = tmp_path / "profiles"

    summary = asc.sync_profiles(
        request=fake,
        base_bundle_id="dev.looper.ios",
        profile_type="IOS_APP_STORE",
        cert_serial="007d448bf5eb355408d30f4ad8d42366db",
        profiles_dir=profiles_dir,
        dry_run=False,
        now=NOW,
    )

    assert summary["certificate_id"] == "CERT_DIST_1"
    assert summary["targets"]["LooperApp"]["action"] == "reused"
    assert summary["targets"]["LooperShareExtension"]["action"] == "created"
    assert summary["targets"]["LooperWidgetsExtension"]["action"] == "created"
    assert ("DELETE", "/v1/profiles/PROF_STALE_SHARE") in fake.calls

    for info in summary["targets"].values():
        installed = Path(info["profile_path"])
        assert installed.is_file()
        assert installed.read_bytes()


def test_sync_profiles_dry_run_makes_no_mutations(tmp_path: Path) -> None:
    fake = _FakeASC(certs=_sample_certs(), bundle_ids=_sample_bundle_ids(), profiles=[])
    profiles_dir = tmp_path / "profiles"

    summary = asc.sync_profiles(
        request=fake,
        base_bundle_id="dev.looper.ios",
        profile_type="IOS_APP_STORE",
        cert_serial="7D448BF5EB355408D30F4AD8D42366DB",
        profiles_dir=profiles_dir,
        dry_run=True,
        now=NOW,
    )

    assert all(m == "GET" for m, _ in fake.calls)
    assert not profiles_dir.exists()
    assert all(info["action"] == "would_create" for info in summary["targets"].values())


def test_sync_profiles_fails_fast_on_missing_bundle_id_or_cert(tmp_path: Path) -> None:
    fake_no_widgets = _FakeASC(
        certs=_sample_certs(),
        bundle_ids=_sample_bundle_ids()[:2],
        profiles=[],
    )
    with pytest.raises(asc.ProvisioningError, match="dev.looper.ios.widgets"):
        asc.sync_profiles(
            request=fake_no_widgets,
            base_bundle_id="dev.looper.ios",
            profile_type="IOS_APP_STORE",
            cert_serial="7D448BF5EB355408D30F4AD8D42366DB",
            profiles_dir=tmp_path,
            dry_run=True,
            now=NOW,
        )

    fake_wrong_cert = _FakeASC(certs=_sample_certs(), bundle_ids=_sample_bundle_ids(), profiles=[])
    with pytest.raises(asc.ProvisioningError, match="No active Apple Distribution certificate"):
        asc.sync_profiles(
            request=fake_wrong_cert,
            base_bundle_id="dev.looper.ios",
            profile_type="IOS_APP_STORE",
            cert_serial="DEADBEEF",
            profiles_dir=tmp_path,
            dry_run=True,
            now=NOW,
        )


# --- XcodeGen project.yml rendering tests ---------------------------------------------------------------------------


def test_render_project_spec_derives_three_bundle_ids_and_manual_signing() -> None:
    source = PROJECT_YML_PATH.read_text(encoding="utf-8")
    rendered = asc.render_project_spec_text(
        source,
        base_bundle_id="com.example.looper",
        marketing_version="1.2.3",
        build_number="42",
        aps_environment="production",
        team_id="TEAM123456",
        signing_identity="Apple Distribution",
        target_profiles={
            "LooperApp": "Looper CI IOS_APP_STORE com.example.looper",
            "LooperShareExtension": "Looper CI IOS_APP_STORE com.example.looper.share",
            "LooperWidgetsExtension": "Looper CI IOS_APP_STORE com.example.looper.widgets",
        },
    )

    doc = yaml.safe_load(rendered)
    assert doc["settings"]["base"]["MARKETING_VERSION"] == "1.2.3"
    assert doc["settings"]["base"]["CURRENT_PROJECT_VERSION"] == "42"

    app = doc["targets"]["LooperApp"]
    share = doc["targets"]["LooperShareExtension"]
    widgets = doc["targets"]["LooperWidgetsExtension"]

    assert app["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"] == "com.example.looper"
    assert share["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"] == "com.example.looper.share"
    assert widgets["settings"]["base"]["PRODUCT_BUNDLE_IDENTIFIER"] == "com.example.looper.widgets"

    assert app["entitlements"]["properties"]["aps-environment"] == "production"
    assert app["entitlements"]["properties"]["keychain-access-groups"] == [
        "$(AppIdentifierPrefix)$(PRODUCT_BUNDLE_IDENTIFIER)"
    ]

    for target_cfg, expected_profile in (
        (app, "Looper CI IOS_APP_STORE com.example.looper"),
        (share, "Looper CI IOS_APP_STORE com.example.looper.share"),
        (widgets, "Looper CI IOS_APP_STORE com.example.looper.widgets"),
    ):
        base = target_cfg["settings"]["base"]
        assert base["CODE_SIGN_STYLE"] == "Manual"
        assert base["DEVELOPMENT_TEAM"] == "TEAM123456"
        assert base["CODE_SIGN_IDENTITY"] == "Apple Distribution"
        assert base["PROVISIONING_PROFILE_SPECIFIER"] == expected_profile
