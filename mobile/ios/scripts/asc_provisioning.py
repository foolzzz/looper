#!/usr/bin/env python3
"""App Store Connect provisioning profile & UDID sync + XcodeGen spec renderer for Looper iOS.

Zero third-party dependencies: uses Python 3 stdlib + ``/usr/bin/openssl`` for ES256 JWT
signing so it runs identically on local macOS hosts and fresh GitHub Hosted macOS runners.

Subcommands:
  sync-profiles       Ensure ACTIVE provisioning profiles exist in App Store Connect for
                      LooperApp + Share + Widgets extensions matching the distribution
                      certificate serial (and registered UDID device set for IOS_APP_ADHOC),
                      install them locally, and emit a JSON map.
  render-project-spec Render a temporary XcodeGen project spec with derived 3-target
                      Bundle IDs, optional version/build overrides, production APNs
                      entitlement, and per-target Manual signing settings.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

ASC_API_BASE = "https://api.appstoreconnect.apple.com"
DEFAULT_BUNDLE_ID = "dev.looper.ios"
DEFAULT_PROFILE_TYPE = "IOS_APP_STORE"
SUPPORTED_PROFILE_TYPES = ("IOS_APP_STORE", "IOS_APP_ADHOC")
MIN_REUSE_VALIDITY_DAYS = 7
MAX_PAGES = 20

TARGET_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("LooperApp", ""),
    ("LooperShareExtension", ".share"),
    ("LooperWidgetsExtension", ".widgets"),
)

_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_HEX_RE = re.compile(r"^[0-9A-Fa-f]+$")
_RE_UDID_MODERN = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}$")
_RE_UDID_USB_24 = re.compile(r"^[0-9A-Fa-f]{24}$")
_RE_UDID_CLASSIC = re.compile(r"^[0-9A-Fa-f]{40}$")


class ProvisioningError(RuntimeError):
    """Raised on validation, signing, or App Store Connect API failures."""


def derive_target_bundle_ids(base_bundle_id: str) -> dict[str, str]:
    """Derive exact Bundle IDs for the main app and its embedded extensions."""
    cleaned = base_bundle_id.strip()
    if not _BUNDLE_ID_RE.match(cleaned):
        raise ProvisioningError(f"Invalid bundle ID: {base_bundle_id!r}")
    return {target: f"{cleaned}{suffix}" for target, suffix in TARGET_SUFFIXES}


def normalize_cert_serial(raw: str) -> str:
    """Normalize a certificate serial number to uppercase hex without leading zeros."""
    cleaned = re.sub(r"[\s:]+", "", (raw or "").strip())
    if cleaned.lower().startswith("0x"):
        cleaned = cleaned[2:]
    if not cleaned or not _HEX_RE.match(cleaned):
        raise ProvisioningError(f"Invalid certificate serial hex: {raw!r}")
    return cleaned.upper().lstrip("0") or "0"


def normalize_udid(raw: str) -> str:
    """Validate and canonicalize an Apple iOS UDID (25-char modern, 24-char USB, or 40-char classic)."""
    cleaned = (raw or "").strip()
    if _RE_UDID_MODERN.match(cleaned):
        return cleaned.upper()
    if _RE_UDID_USB_24.match(cleaned):
        upper = cleaned.upper()
        return f"{upper[:8]}-{upper[8:]}"
    if _RE_UDID_CLASSIC.match(cleaned):
        return cleaned.lower()
    raise ProvisioningError("Invalid iOS UDID format (expected 25-char XXXXXXXX-XXXXXXXXXXXXXXXX, 24-hex USB, or 40-hex)")


def parse_adhoc_udids(text: str) -> list[tuple[str, str]]:
    """Parse newline-delimited ``Name=UDID``, ``Name<TAB>UDID``, or bare ``UDID`` entries.

    Skips blank lines and ``#`` comments, deduplicates by canonical UDID preserving order.
    """
    seen: set[str] = set()
    devices: list[tuple[str, str]] = []
    for line_no, raw_line in enumerate((text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            raw_name, raw_udid = line.split("=", 1)
        elif "\t" in line:
            raw_name, raw_udid = line.split("\t", 1)
        else:
            raw_name, raw_udid = "", line
        try:
            udid = normalize_udid(raw_udid)
        except ProvisioningError as exc:
            raise ProvisioningError(f"Line {line_no} in UDID list: {exc}") from None
        if udid in seen:
            continue
        seen.add(udid)
        name = re.sub(r"[\r\n\t]+", " ", raw_name).strip()[:60]
        if not name:
            name = f"Looper-iOS-{udid[-6:]}"
        devices.append((name, udid))
    return devices


def extract_cert_serial_from_pem(cert_pem_path: Path, openssl_bin: str = "/usr/bin/openssl") -> str:
    """Extract normalized hex serial number from a PEM (or DER) X.509 certificate."""
    if not cert_pem_path.is_file():
        raise ProvisioningError(f"Certificate file not found: {cert_pem_path}")
    data = cert_pem_path.read_bytes()
    inform = "PEM" if b"-----BEGIN CERTIFICATE-----" in data else "DER"
    proc = subprocess.run(
        [openssl_bin, "x509", "-inform", inform, "-in", str(cert_pem_path), "-noout", "-serial"],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ProvisioningError(f"openssl failed to read certificate serial: {proc.stderr.strip()}")
    match = re.search(r"serial=([0-9A-Fa-f:]+)", proc.stdout)
    if not match:
        raise ProvisioningError(f"Could not parse certificate serial from openssl output: {proc.stdout!r}")
    return normalize_cert_serial(match.group(1))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def der_ecdsa_sig_to_raw(der: bytes, component_size: int = 32) -> bytes:
    """Convert an ASN.1 DER ECDSA signature (SEQUENCE { INTEGER r, INTEGER s }) to raw R||S."""
    if len(der) < 8 or der[0] != 0x30:
        raise ProvisioningError("Invalid DER ECDSA signature header")
    idx = 1
    seq_len = der[idx]
    idx += 1
    if seq_len & 0x80:
        len_bytes = seq_len & 0x7F
        if len_bytes == 0 or idx + len_bytes > len(der):
            raise ProvisioningError("Invalid DER ECDSA sequence length")
        idx += len_bytes

    def _read_int(pos: int) -> tuple[bytes, int]:
        if pos + 2 > len(der) or der[pos] != 0x02:
            raise ProvisioningError("Invalid DER INTEGER marker in ECDSA signature")
        length = der[pos + 1]
        start = pos + 2
        end = start + length
        if length == 0 or end > len(der):
            raise ProvisioningError("Truncated DER INTEGER in ECDSA signature")
        raw = der[start:end].lstrip(b"\x00")
        if len(raw) > component_size:
            raise ProvisioningError(f"ECDSA integer component exceeds {component_size} bytes")
        return raw.rjust(component_size, b"\x00"), end

    r, idx = _read_int(idx)
    s, _ = _read_int(idx)
    return r + s


def generate_asc_jwt(
    *,
    key_id: str,
    issuer_id: str,
    key_path: Path,
    now: int | None = None,
    ttl_seconds: int = 900,
    openssl_bin: str = "/usr/bin/openssl",
) -> str:
    """Create an ES256 App Store Connect API JWT using ``/usr/bin/openssl``."""
    if not key_id.strip() or not issuer_id.strip():
        raise ProvisioningError("API key ID and issuer ID must be non-empty")
    if not key_path.is_file():
        raise ProvisioningError(f"API key .p8 file not found: {key_path}")
    issued_at = int(time.time()) if now is None else int(now)
    header = _b64url(json.dumps({"alg": "ES256", "kid": key_id.strip(), "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps(
            {
                "iss": issuer_id.strip(),
                "iat": issued_at - 10,
                "exp": issued_at + ttl_seconds,
                "aud": "appstoreconnect-v1",
            },
            separators=(",", ":"),
        ).encode()
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    proc = subprocess.run(
        [openssl_bin, "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise ProvisioningError(f"openssl ES256 signing failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    raw_sig = der_ecdsa_sig_to_raw(proc.stdout)
    return f"{header}.{payload}.{_b64url(raw_sig)}"


def make_asc_requester(token: str, base_url: str = ASC_API_BASE) -> Callable[[str, str, dict[str, Any] | None], dict[str, Any]]:
    """Build an authenticated HTTP JSON requester for App Store Connect API."""
    clean_base = base_url.rstrip("/")

    def request(method: str, path_or_url: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = path_or_url if path_or_url.startswith("https://") else f"{clean_base}{path_or_url}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "looper-ios-asc-provisioning",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "replace")
            detail = _summarize_asc_error(err_body)
            raise ProvisioningError(f"ASC API {method} {url} failed with HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError as exc:
            raise ProvisioningError(f"ASC API {method} {url} network error: {exc.reason}") from None

    return request


def _summarize_asc_error(raw: str) -> str:
    try:
        parsed = json.loads(raw)
        errors = parsed.get("errors") or []
        if errors:
            parts = [f"{e.get('code', '')}: {e.get('detail') or e.get('title') or ''}".strip(": ") for e in errors[:3]]
            return "; ".join(parts)
    except Exception:
        pass
    return raw[:300].strip()


def _paginate_get(
    request: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
    path: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    data: list[dict[str, Any]] = []
    included: list[dict[str, Any]] = []
    next_url: str | None = path
    pages = 0
    while next_url:
        pages += 1
        if pages > MAX_PAGES:
            raise ProvisioningError(f"Exceeded pagination limit ({MAX_PAGES}) fetching {path}")
        payload = request("GET", next_url, None)
        data.extend(payload.get("data") or [])
        included.extend(payload.get("included") or [])
        next_url = (payload.get("links") or {}).get("next")
    return data, included


def _parse_iso_ts(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def sync_devices(
    *,
    request: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
    desired_devices: list[tuple[str, str]],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently register iOS UDIDs in App Store Connect without logging plaintext UDIDs."""
    if not desired_devices:
        raise ProvisioningError("At least one iOS device UDID is required for IOS_APP_ADHOC provisioning")

    existing_rows, _ = _paginate_get(request, "/v1/devices?filter[platform]=IOS&limit=200")
    existing_by_udid: dict[str, dict[str, Any]] = {}
    for row in existing_rows:
        attrs = row.get("attributes") or {}
        raw_udid = attrs.get("udid") or ""
        try:
            canon = normalize_udid(raw_udid)
        except ProvisioningError:
            continue
        existing_by_udid[canon] = row

    device_ids: list[str] = []
    reused_count = 0
    created_count = 0
    would_create_count = 0

    for name, udid in desired_devices:
        existing = existing_by_udid.get(udid)
        if existing is not None:
            status = (existing.get("attributes") or {}).get("status") or ""
            if status != "ENABLED":
                raise ProvisioningError(
                    f"Device {name!r} is registered in Apple Developer Portal with status={status!r} (must be ENABLED)"
                )
            device_ids.append(existing["id"])
            reused_count += 1
            continue

        if dry_run:
            would_create_count += 1
            continue

        created = request(
            "POST",
            "/v1/devices",
            {
                "data": {
                    "type": "devices",
                    "attributes": {
                        "name": name,
                        "platform": "IOS",
                        "udid": udid,
                    },
                }
            },
        )
        row = created.get("data")
        if not row or not row.get("id"):
            raise ProvisioningError(f"ASC API returned empty device payload when registering {name!r}")
        device_ids.append(row["id"])
        existing_by_udid[udid] = row
        created_count += 1

    return {
        "device_ids": sorted(set(device_ids)),
        "requested_count": len(desired_devices),
        "reused_count": reused_count,
        "created_count": created_count,
        "would_create_count": would_create_count,
    }


def _profile_matches_base(
    profile: dict[str, Any],
    *,
    bundle_resource_id: str,
    cert_id: str,
    now: dt.datetime,
) -> bool:
    attrs = profile.get("attributes") or {}
    if attrs.get("profileState") != "ACTIVE":
        return False
    exp = _parse_iso_ts(attrs.get("expirationDate"))
    if exp is None or exp < now + dt.timedelta(days=MIN_REUSE_VALIDITY_DAYS):
        return False
    rels = profile.get("relationships") or {}
    bid_rel = ((rels.get("bundleId") or {}).get("data") or {}).get("id")
    if bid_rel != bundle_resource_id:
        return False
    cert_rels = [c.get("id") for c in ((rels.get("certificates") or {}).get("data") or [])]
    return cert_id in cert_rels


def _profile_device_ids(
    request: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
    profile: dict[str, Any],
) -> set[str]:
    rows, _ = _paginate_get(request, f"/v1/profiles/{profile['id']}/devices?limit=200")
    return {str(r["id"]) for r in rows if r.get("id")}


def managed_profile_name(profile_type: str, bundle_id: str) -> str:
    return f"Looper CI {profile_type} {bundle_id}"


def sync_profiles(
    *,
    request: Callable[[str, str, dict[str, Any] | None], dict[str, Any]],
    base_bundle_id: str,
    profile_type: str,
    cert_serial: str,
    profiles_dir: Path,
    desired_devices: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Ensure active provisioning profiles for all 3 targets and install them locally."""
    if profile_type not in SUPPORTED_PROFILE_TYPES:
        raise ProvisioningError(f"Unsupported profile_type {profile_type!r}; expected one of {SUPPORTED_PROFILE_TYPES}")

    target_bundles = derive_target_bundle_ids(base_bundle_id)
    normalized_serial = normalize_cert_serial(cert_serial)
    current_time = now or dt.datetime.now(dt.timezone.utc)

    device_sync_summary: dict[str, Any] | None = None
    target_device_ids: list[str] = []
    if profile_type == "IOS_APP_ADHOC":
        device_sync_summary = sync_devices(
            request=request,
            desired_devices=desired_devices or [],
            dry_run=dry_run,
        )
        target_device_ids = device_sync_summary["device_ids"]

    # 1. Resolve matching Distribution certificate
    certs, _ = _paginate_get(request, "/v1/certificates?limit=200")
    matched_cert: dict[str, Any] | None = None
    for cert in certs:
        attrs = cert.get("attributes") or {}
        if attrs.get("certificateType") not in ("DISTRIBUTION", "IOS_DISTRIBUTION"):
            continue
        raw_serial = attrs.get("serialNumber") or ""
        try:
            if normalize_cert_serial(raw_serial) == normalized_serial:
                matched_cert = cert
                break
        except ProvisioningError:
            continue
    if matched_cert is None:
        raise ProvisioningError(
            f"No active Apple Distribution certificate in App Store Connect matches serial {normalized_serial}"
        )
    cert_id = matched_cert["id"]

    # 2. Resolve all 3 Bundle ID resources
    encoded_filter = urllib.parse.quote(base_bundle_id.strip(), safe="")
    bundle_rows, _ = _paginate_get(request, f"/v1/bundleIds?filter[identifier]={encoded_filter}&limit=200")
    bundle_id_map: dict[str, str] = {}
    for row in bundle_rows:
        ident = (row.get("attributes") or {}).get("identifier")
        if ident:
            bundle_id_map[ident] = row["id"]
    missing = [bid for bid in target_bundles.values() if bid not in bundle_id_map]
    if missing:
        raise ProvisioningError(f"Missing Bundle ID(s) in Apple Developer Portal: {', '.join(missing)}")

    # 3. Fetch existing profiles for this profileType
    existing_profiles, _ = _paginate_get(
        request,
        f"/v1/profiles?filter[profileType]={urllib.parse.quote(profile_type, safe='')}"
        "&include=bundleId,certificates&limit=200",
    )

    if not dry_run:
        profiles_dir.mkdir(parents=True, exist_ok=True)

    result_targets: dict[str, dict[str, Any]] = {}
    desired_device_id_set = set(target_device_ids)
    has_unregistered_devices = bool(device_sync_summary and device_sync_summary["would_create_count"] > 0)

    for target_name, bundle_id in target_bundles.items():
        bundle_res_id = bundle_id_map[bundle_id]
        desired_name = managed_profile_name(profile_type, bundle_id)

        candidates = [
            p
            for p in existing_profiles
            if _profile_matches_base(p, bundle_resource_id=bundle_res_id, cert_id=cert_id, now=current_time)
        ]
        # Prefer our managed profile name if present
        candidates.sort(key=lambda p: (0 if (p.get("attributes") or {}).get("name") == desired_name else 1))

        chosen: dict[str, Any] | None = None
        if profile_type == "IOS_APP_ADHOC":
            if not has_unregistered_devices:
                for cand in candidates:
                    if _profile_device_ids(request, cand) == desired_device_id_set:
                        chosen = cand
                        break
        elif candidates:
            chosen = candidates[0]

        action = "reused"
        if chosen is None:
            action = "would_create" if dry_run else "created"
            if not dry_run:
                # Delete stale profile with the exact same managed name to avoid name collision
                for old in existing_profiles:
                    if (old.get("attributes") or {}).get("name") == desired_name:
                        request("DELETE", f"/v1/profiles/{old['id']}", None)
                relationships: dict[str, Any] = {
                    "bundleId": {"data": {"type": "bundleIds", "id": bundle_res_id}},
                    "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
                }
                if profile_type == "IOS_APP_ADHOC":
                    relationships["devices"] = {
                        "data": [{"type": "devices", "id": did} for did in target_device_ids]
                    }
                created = request(
                    "POST",
                    "/v1/profiles",
                    {
                        "data": {
                            "type": "profiles",
                            "attributes": {
                                "name": desired_name,
                                "profileType": profile_type,
                            },
                            "relationships": relationships,
                        }
                    },
                )
                chosen = created.get("data")
                if not chosen:
                    raise ProvisioningError(f"ASC API returned empty profile payload for {bundle_id}")

        if chosen is not None:
            attrs = chosen.get("attributes") or {}
            profile_uuid = str(attrs.get("uuid") or "")
            profile_name = str(attrs.get("name") or desired_name)
            profile_content = attrs.get("profileContent") or ""
            profile_path = profiles_dir / f"{profile_uuid}.mobileprovision" if profile_uuid else None
            if not dry_run:
                if not profile_uuid or not profile_content:
                    raise ProvisioningError(f"Profile for {bundle_id} is missing uuid or profileContent")
                decoded = base64.b64decode(profile_content)
                assert profile_path is not None
                profile_path.write_bytes(decoded)
                os.chmod(profile_path, 0o600)
            result_targets[target_name] = {
                "bundle_id": bundle_id,
                "profile_id": chosen["id"],
                "profile_uuid": profile_uuid,
                "profile_name": profile_name,
                "profile_path": str(profile_path) if profile_path else "",
                "action": action,
            }
        else:
            result_targets[target_name] = {
                "bundle_id": bundle_id,
                "profile_id": "",
                "profile_uuid": "",
                "profile_name": desired_name,
                "profile_path": "",
                "action": action,
            }

    summary: dict[str, Any] = {
        "base_bundle_id": base_bundle_id.strip(),
        "profile_type": profile_type,
        "certificate_id": cert_id,
        "certificate_serial": normalized_serial,
        "targets": result_targets,
    }
    if device_sync_summary is not None:
        summary["devices"] = {
            "requested_count": device_sync_summary["requested_count"],
            "reused_count": device_sync_summary["reused_count"],
            "created_count": device_sync_summary["created_count"],
            "would_create_count": device_sync_summary["would_create_count"],
        }
    return summary


def render_project_spec_text(
    source_text: str,
    *,
    base_bundle_id: str | None = None,
    marketing_version: str | None = None,
    build_number: str | None = None,
    aps_environment: str | None = None,
    team_id: str | None = None,
    signing_identity: str | None = None,
    target_profiles: dict[str, str] | None = None,
) -> str:
    """Render an updated XcodeGen ``project.yml`` with derived 3-target Bundle IDs and signing.

    Uses pure Python stdlib line-structured rewriting so no PyYAML dependency is required on
    fresh macOS runners, while asserting that every expected target block was patched.
    """
    derived_bundles = derive_target_bundle_ids(base_bundle_id) if base_bundle_id else None
    lines = source_text.splitlines()
    out: list[str] = []

    current_target: str | None = None
    in_targets = False
    patched_bundles: set[str] = set()
    patched_manual: set[str] = set()
    patched_aps = False
    patched_marketing = False
    patched_build = False

    def _yaml_quote(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    for line in lines:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))

        if indent == 0 and stripped and not stripped.startswith("#"):
            in_targets = stripped == "targets:"
            current_target = None
        elif in_targets and indent == 2 and stripped.endswith(":") and not stripped.startswith("#"):
            current_target = stripped[:-1]

        if marketing_version is not None and re.match(r"^\s*MARKETING_VERSION:\s*", line):
            out.append(f"{' ' * indent}MARKETING_VERSION: {_yaml_quote(marketing_version)}")
            patched_marketing = True
            continue

        if build_number is not None and re.match(r"^\s*CURRENT_PROJECT_VERSION:\s*", line):
            out.append(f"{' ' * indent}CURRENT_PROJECT_VERSION: {_yaml_quote(build_number)}")
            patched_build = True
            continue

        if aps_environment is not None and current_target == "LooperApp" and re.match(r"^\s*aps-environment:\s*", line):
            out.append(f"{' ' * indent}aps-environment: {aps_environment}")
            patched_aps = True
            continue

        if derived_bundles and current_target in derived_bundles and re.match(r"^\s*PRODUCT_BUNDLE_IDENTIFIER:\s*", line):
            out.append(f"{' ' * indent}PRODUCT_BUNDLE_IDENTIFIER: {derived_bundles[current_target]}")
            patched_bundles.add(current_target)
            continue

        if target_profiles and current_target in target_profiles and re.match(r"^\s*CODE_SIGN_STYLE:\s*", line):
            if not team_id:
                raise ProvisioningError("team_id is required when target_profiles are supplied")
            pad = " " * indent
            identity = signing_identity or "Apple Distribution"
            out.append(f"{pad}CODE_SIGN_STYLE: Manual")
            out.append(f"{pad}DEVELOPMENT_TEAM: {team_id}")
            out.append(f"{pad}CODE_SIGN_IDENTITY: {_yaml_quote(identity)}")
            out.append(f"{pad}PROVISIONING_PROFILE_SPECIFIER: {_yaml_quote(target_profiles[current_target])}")
            patched_manual.add(current_target)
            continue

        out.append(line)

    if derived_bundles and patched_bundles != set(derived_bundles):
        missing = sorted(set(derived_bundles) - patched_bundles)
        raise ProvisioningError(f"Failed to patch PRODUCT_BUNDLE_IDENTIFIER for target(s): {', '.join(missing)}")
    if target_profiles and patched_manual != set(target_profiles):
        missing = sorted(set(target_profiles) - patched_manual)
        raise ProvisioningError(f"Failed to patch Manual signing for target(s): {', '.join(missing)}")
    if aps_environment is not None and not patched_aps:
        raise ProvisioningError("Failed to patch aps-environment in LooperApp entitlements")
    if marketing_version is not None and not patched_marketing:
        raise ProvisioningError("Failed to patch MARKETING_VERSION in project.yml")
    if build_number is not None and not patched_build:
        raise ProvisioningError("Failed to patch CURRENT_PROJECT_VERSION in project.yml")

    return "\n".join(out) + ("\n" if source_text.endswith("\n") else "")


def _cmd_sync_profiles(args: argparse.Namespace) -> int:
    cert_serial = args.cert_serial
    if not cert_serial and args.cert_pem:
        cert_serial = extract_cert_serial_from_pem(Path(args.cert_pem))
    if not cert_serial:
        raise ProvisioningError("Either --cert-serial or --cert-pem is required")

    desired_devices: list[tuple[str, str]] | None = None
    if args.udids_file:
        udids_path = Path(args.udids_file)
        if not udids_path.is_file():
            raise ProvisioningError(f"UDIDs file not found: {udids_path}")
        desired_devices = parse_adhoc_udids(udids_path.read_text(encoding="utf-8"))
    elif args.profile_type == "IOS_APP_ADHOC":
        raise ProvisioningError("--udids-file is required when --profile-type=IOS_APP_ADHOC")

    token = generate_asc_jwt(
        key_id=args.api_key,
        issuer_id=args.api_issuer,
        key_path=Path(args.api_key_path),
    )
    requester = make_asc_requester(token)
    summary = sync_profiles(
        request=requester,
        base_bundle_id=args.bundle_id,
        profile_type=args.profile_type,
        cert_serial=cert_serial,
        profiles_dir=Path(args.profiles_dir).expanduser(),
        desired_devices=desired_devices,
        dry_run=args.dry_run,
    )
    if args.output_json:
        out_path = Path(args.output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if "devices" in summary:
        dev = summary["devices"]
        print(
            f"[asc-provisioning] devices synced: requested={dev['requested_count']} "
            f"reused={dev['reused_count']} created={dev['created_count']} would_create={dev['would_create_count']}"
        )
    for target, info in summary["targets"].items():
        print(
            f"[asc-provisioning] {target} ({info['bundle_id']}): {info['action']} "
            f"profile={info['profile_name']!r} uuid={info['profile_uuid'] or 'dry-run'}"
        )
    return 0


def _cmd_render_project_spec(args: argparse.Namespace) -> int:
    src = Path(args.input).read_text(encoding="utf-8")
    target_profiles: dict[str, str] | None = None
    if args.profiles_json:
        payload = json.loads(Path(args.profiles_json).read_text(encoding="utf-8"))
        targets_obj = payload.get("targets") or {}
        target_profiles = {name: str(info["profile_name"]) for name, info in targets_obj.items()}
    rendered = render_project_spec_text(
        src,
        base_bundle_id=args.bundle_id or None,
        marketing_version=args.marketing_version or None,
        build_number=args.build_number or None,
        aps_environment=args.aps_environment or None,
        team_id=args.team_id or None,
        signing_identity=args.signing_identity or None,
        target_profiles=target_profiles,
    )
    Path(args.output).write_text(rendered, encoding="utf-8")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="App Store Connect provisioning sync and XcodeGen spec renderer.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync-profiles", help="Sync and install iOS provisioning profiles via ASC API.")
    p_sync.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID)
    p_sync.add_argument("--profile-type", default=DEFAULT_PROFILE_TYPE, choices=SUPPORTED_PROFILE_TYPES)
    p_sync.add_argument("--cert-serial", default="")
    p_sync.add_argument("--cert-pem", default="")
    p_sync.add_argument("--udids-file", default="", help="Path to newline-delimited Name=UDID file (for IOS_APP_ADHOC)")
    p_sync.add_argument("--api-key", required=True)
    p_sync.add_argument("--api-issuer", required=True)
    p_sync.add_argument("--api-key-path", required=True)
    p_sync.add_argument("--profiles-dir", default="~/Library/MobileDevice/Provisioning Profiles")
    p_sync.add_argument("--output-json", default="")
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.set_defaults(func=_cmd_sync_profiles)

    p_render = sub.add_parser("render-project-spec", help="Render temporary XcodeGen project.yml for release archive.")
    p_render.add_argument("--input", required=True)
    p_render.add_argument("--output", required=True)
    p_render.add_argument("--bundle-id", default="")
    p_render.add_argument("--marketing-version", default="")
    p_render.add_argument("--build-number", default="")
    p_render.add_argument("--aps-environment", default="")
    p_render.add_argument("--team-id", default="")
    p_render.add_argument("--signing-identity", default="Apple Distribution")
    p_render.add_argument("--profiles-json", default="")
    p_render.set_defaults(func=_cmd_render_project_spec)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ProvisioningError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
