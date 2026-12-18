#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IOS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ICON_PATH="${IOS_DIR}/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png"
EXPORT_TEMPLATE="${IOS_DIR}/ExportOptions-AppStore.plist.template"
ASC_SCRIPT="${SCRIPT_DIR}/asc_provisioning.py"

VERIFY_ONLY=0
DO_UPLOAD=0
TEAM_ID=""
BUNDLE_ID=""
MARKETING_VERSION=""
BUILD_NUMBER=""
PROFILES_JSON=""
SIGNING_IDENTITY="Apple Distribution"
API_KEY=""
API_ISSUER=""
API_KEY_PATH=""
OUTPUT_DIR=""

usage() {
  cat <<'EOF'
Usage:
  bash scripts/ship-testflight.sh --verify-only
  bash scripts/ship-testflight.sh --team-id <TEAM_ID> [OPTIONS]

Build, archive, export, and optionally upload LooperApp (iOS arm64) to TestFlight.

Modes & Options:
  --verify-only                 Generate Xcode project, validate 1024x1024 opaque RGB AppIcon,
                                and run an unsigned Release archive for generic/platform=iOS.
  --team-id <TEAM_ID>           Apple Developer Team ID (required for signed archive/export).
  --bundle-id <BUNDLE_ID>       Override main app Bundle ID (default: dev.looper.ios);
                                automatically derives <id>.share and <id>.widgets for extensions.
  --marketing-version <X.Y.Z>   Override MARKETING_VERSION (CFBundleShortVersionString) across all targets.
  --build-number <N>            Override CURRENT_PROJECT_VERSION (CFBundleVersion) across all targets.
  --profiles-json <PATH>        JSON output from scripts/asc_provisioning.py sync-profiles for
                                deterministic Manual signing (recommended for GitHub Actions CI).
  --signing-identity <NAME>     Code signing identity for Manual signing (default: Apple Distribution).
  --api-key <KEY_ID>            App Store Connect API Key ID (required with --upload).
  --api-issuer <ISSUER_ID>      App Store Connect Issuer UUID (required with --upload).
  --api-key-path <PATH.p8>      Path to AuthKey_<KEY_ID>.p8 private key (required with --upload).
  --output-dir <DIR>            Directory to keep exported .xcarchive and .ipa (default: temp dir).
  --upload                      Upload exported IPA to TestFlight via xcrun altool --upload-app.
  -h, --help                    Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --team-id)
      TEAM_ID="${2:-}"
      shift 2
      ;;
    --bundle-id)
      BUNDLE_ID="${2:-}"
      shift 2
      ;;
    --marketing-version)
      MARKETING_VERSION="${2:-}"
      shift 2
      ;;
    --build-number)
      BUILD_NUMBER="${2:-}"
      shift 2
      ;;
    --profiles-json)
      PROFILES_JSON="${2:-}"
      shift 2
      ;;
    --signing-identity)
      SIGNING_IDENTITY="${2:-}"
      shift 2
      ;;
    --api-key)
      API_KEY="${2:-}"
      shift 2
      ;;
    --api-issuer)
      API_ISSUER="${2:-}"
      shift 2
      ;;
    --api-key-path)
      API_KEY_PATH="${2:-}"
      shift 2
      ;;
    --output-dir)
      OUTPUT_DIR="${2:-}"
      shift 2
      ;;
    --upload)
      DO_UPLOAD=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

verify_app_icon() {
  if [[ ! -f "${ICON_PATH}" ]]; then
    echo "ERROR: Missing iOS AppIcon at ${ICON_PATH}" >&2
    exit 1
  fi

  python3 - "${ICON_PATH}" <<'PY'
import struct
import sys
from pathlib import Path

p = Path(sys.argv[1])
data = p.read_bytes()
if data[:8] != b"\x89PNG\r\n\x1a\n":
    raise SystemExit(f"ERROR: {p} is not a valid PNG file")
width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
if width != 1024 or height != 1024:
    raise SystemExit(f"ERROR: {p} must be 1024x1024, got {width}x{height}")
if bit_depth != 8 or color_type != 2:
    raise SystemExit(
        f"ERROR: {p} must be strictly opaque 8-bit RGB (color_type=2, zero alpha) "
        f"to pass App Store Connect ITMS-90717; got {bit_depth}-bit color_type={color_type}"
    )
print(f"Verified AppIcon PNG: {width}x{height}, 8-bit opaque RGB (color_type=2, zero alpha)")
PY

  if command -v sips >/dev/null 2>&1; then
    HAS_ALPHA="$(sips -g hasAlpha "${ICON_PATH}" 2>/dev/null | awk '/hasAlpha:/ {print $2}')"
    if [[ "${HAS_ALPHA}" != "no" ]]; then
      echo "ERROR: sips reports hasAlpha=${HAS_ALPHA} for ${ICON_PATH} (must be 'no')" >&2
      exit 1
    fi
  fi
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "ERROR: Required tool '$1' not found in PATH" >&2
    exit 1
  fi
}

require_cmd xcodegen
require_cmd xcodebuild
require_cmd python3

if [[ "${VERIFY_ONLY}" -eq 0 ]]; then
  if [[ -z "${TEAM_ID}" ]]; then
    echo "ERROR: --team-id <TEAM_ID> is required unless --verify-only is passed." >&2
    usage >&2
    exit 2
  fi
  if [[ -n "${PROFILES_JSON}" && ! -f "${PROFILES_JSON}" ]]; then
    echo "ERROR: Profiles JSON file not found: ${PROFILES_JSON}" >&2
    exit 1
  fi
  if [[ "${DO_UPLOAD}" -eq 1 ]]; then
    if [[ -z "${API_KEY}" || -z "${API_ISSUER}" || -z "${API_KEY_PATH}" ]]; then
      echo "ERROR: --upload requires --api-key, --api-issuer, and --api-key-path." >&2
      exit 2
    fi
    if [[ ! -f "${API_KEY_PATH}" ]]; then
      echo "ERROR: API key file not found: ${API_KEY_PATH}" >&2
      exit 1
    fi
  fi
fi

cd "${IOS_DIR}"

TMP_WORK="$(mktemp -d "${TMPDIR:-/tmp}/looper-ios-ship-XXXXXX")"
GENERATED_SPEC="${IOS_DIR}/.project.generated.yml"
cleanup() {
  rm -rf "${TMP_WORK}"
  rm -f "${GENERATED_SPEC}"
}
trap cleanup EXIT

echo "[1/4] Verifying 1024x1024 opaque RGB AppIcon..."
verify_app_icon

echo "[2/4] Generating Looper.xcodeproj via XcodeGen..."
if [[ "${VERIFY_ONLY}" -eq 1 ]]; then
  xcodegen generate
else
  RENDER_ARGS=(
    "${ASC_SCRIPT}"
    render-project-spec
    --input "${IOS_DIR}/project.yml"
    --output "${GENERATED_SPEC}"
    --aps-environment production
    --team-id "${TEAM_ID}"
    --signing-identity "${SIGNING_IDENTITY}"
  )
  if [[ -n "${BUNDLE_ID}" ]]; then
    RENDER_ARGS+=(--bundle-id "${BUNDLE_ID}")
  fi
  if [[ -n "${MARKETING_VERSION}" ]]; then
    RENDER_ARGS+=(--marketing-version "${MARKETING_VERSION}")
  fi
  if [[ -n "${BUILD_NUMBER}" ]]; then
    RENDER_ARGS+=(--build-number "${BUILD_NUMBER}")
  fi
  if [[ -n "${PROFILES_JSON}" ]]; then
    RENDER_ARGS+=(--profiles-json "${PROFILES_JSON}")
  fi
  python3 "${RENDER_ARGS[@]}"
  xcodegen generate --spec "${GENERATED_SPEC}"
fi

if ! grep -q "Assets.xcassets in Resources" "${IOS_DIR}/Looper.xcodeproj/project.pbxproj"; then
  echo "ERROR: Assets.xcassets was not added to PBXResourcesBuildPhase in Looper.xcodeproj" >&2
  exit 1
fi
echo "Verified Assets.xcassets is included in LooperApp Resources build phase."

if [[ "${VERIFY_ONLY}" -eq 1 ]]; then
  ARCHIVE_PATH="${TMP_WORK}/LooperApp.xcarchive"
  echo "[3/4] Running unsigned real-device Release archive (generic/platform=iOS)..."
  xcodebuild \
    -project "${IOS_DIR}/Looper.xcodeproj" \
    -scheme LooperApp \
    -configuration Release \
    -destination "generic/platform=iOS" \
    -archivePath "${ARCHIVE_PATH}" \
    archive \
    CODE_SIGNING_ALLOWED=NO \
    CODE_SIGNING_REQUIRED=NO \
    CODE_SIGN_IDENTITY=""

  echo "[4/4] Verifying archived app bundle metadata..."
  APP_BUNDLE="${ARCHIVE_PATH}/Products/Applications/Looper.app"
  if [[ ! -d "${APP_BUNDLE}" ]]; then
    echo "ERROR: Expected app bundle at ${APP_BUNDLE}" >&2
    exit 1
  fi
  if [[ -f "${APP_BUNDLE}/Info.plist" ]] && [[ -x /usr/libexec/PlistBuddy ]]; then
    EXEMPT="$(/usr/libexec/PlistBuddy -c 'Print :ITSAppUsesNonExemptEncryption' "${APP_BUNDLE}/Info.plist" 2>/dev/null || true)"
    if [[ "${EXEMPT}" != "false" ]]; then
      echo "ERROR: ITSAppUsesNonExemptEncryption expected 'false' in archived Info.plist, got '${EXEMPT}'" >&2
      exit 1
    fi
    echo "Verified ITSAppUsesNonExemptEncryption=false in archived Info.plist."

    # On iOS 10+, setting NSAllowsLocalNetworking (or InWebContent/ForMedia) alongside
    # NSAllowsArbitraryLoads causes ATS to ignore NSAllowsArbitraryLoads and reject
    # plaintext HTTP to non-RFC1918 private addresses such as Tailscale CGNAT (100.64.0.0/10).
    for PLIST_PATH in \
      "${APP_BUNDLE}/Info.plist" \
      "${APP_BUNDLE}/PlugIns/LooperShareExtension.appex/Info.plist"; do
      if [[ ! -f "${PLIST_PATH}" ]]; then
        echo "ERROR: Expected archived Info.plist at ${PLIST_PATH}" >&2
        exit 1
      fi
      ALLOWS_ARB="$(/usr/libexec/PlistBuddy -c 'Print :NSAppTransportSecurity:NSAllowsArbitraryLoads' "${PLIST_PATH}" 2>/dev/null || true)"
      if [[ "${ALLOWS_ARB}" != "true" ]]; then
        echo "ERROR: NSAppTransportSecurity:NSAllowsArbitraryLoads expected 'true' in ${PLIST_PATH}, got '${ALLOWS_ARB}'" >&2
        exit 1
      fi
      for CONFLICT_KEY in NSAllowsLocalNetworking NSAllowsArbitraryLoadsInWebContent NSAllowsArbitraryLoadsForMedia; do
        CONFLICT_VAL="$(/usr/libexec/PlistBuddy -c "Print :NSAppTransportSecurity:${CONFLICT_KEY}" "${PLIST_PATH}" 2>/dev/null || true)"
        if [[ -n "${CONFLICT_VAL}" ]]; then
          echo "ERROR: ${CONFLICT_KEY} must not be set alongside NSAllowsArbitraryLoads in ${PLIST_PATH} (iOS 10+ ignores NSAllowsArbitraryLoads when ${CONFLICT_KEY} is present)" >&2
          exit 1
        fi
      done
    done
    echo "Verified NSAppTransportSecurity has NSAllowsArbitraryLoads=true without conflicting ATS override keys."
  fi
  echo "Verification archive succeeded cleanly."
  exit 0
fi

if [[ -n "${OUTPUT_DIR}" ]]; then
  mkdir -p "${OUTPUT_DIR}"
  WORK_OUT="${OUTPUT_DIR}"
else
  WORK_OUT="${TMP_WORK}/out"
  mkdir -p "${WORK_OUT}"
fi

ARCHIVE_PATH="${WORK_OUT}/LooperApp.xcarchive"
EXPORT_DIR="${WORK_OUT}/export"
RENDERED_PLIST="${TMP_WORK}/ExportOptions-AppStore.plist"

ARCHIVE_ARGS=(
  -project "${IOS_DIR}/Looper.xcodeproj"
  -scheme LooperApp
  -configuration Release
  -destination "generic/platform=iOS"
  -archivePath "${ARCHIVE_PATH}"
)

if [[ -z "${PROFILES_JSON}" ]]; then
  ARCHIVE_ARGS+=(-allowProvisioningUpdates)
  if [[ -n "${API_KEY}" && -n "${API_ISSUER}" && -n "${API_KEY_PATH}" ]]; then
    ARCHIVE_ARGS+=(
      -authenticationKeyPath "${API_KEY_PATH}"
      -authenticationKeyID "${API_KEY}"
      -authenticationKeyIssuerID "${API_ISSUER}"
    )
  fi
fi

ARCHIVE_ARGS+=(
  archive
  "DEVELOPMENT_TEAM=${TEAM_ID}"
)

echo "[3/4] Running signed Release archive for Team ${TEAM_ID}..."
xcodebuild "${ARCHIVE_ARGS[@]}"

if [[ ! -f "${EXPORT_TEMPLATE}" ]]; then
  echo "ERROR: Missing export options template: ${EXPORT_TEMPLATE}" >&2
  exit 1
fi

python3 - "${EXPORT_TEMPLATE}" "${RENDERED_PLIST}" "${TEAM_ID}" "${PROFILES_JSON}" "${SIGNING_IDENTITY}" <<'PY'
import json
import plistlib
import sys
from pathlib import Path

template_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
team_id = sys.argv[3]
profiles_json_arg = sys.argv[4]
signing_identity = sys.argv[5]

raw = template_path.read_text(encoding="utf-8").replace("__TEAM_ID__", team_id)
plist_data = plistlib.loads(raw.encode("utf-8"))
# Export a local IPA file so it can be inspected and uploaded via altool.
plist_data["destination"] = "export"
plist_data["teamID"] = team_id

if profiles_json_arg:
    payload = json.loads(Path(profiles_json_arg).read_text(encoding="utf-8"))
    targets = payload.get("targets") or {}
    mapping = {
        str(info["bundle_id"]): str(info["profile_name"])
        for info in targets.values()
        if info.get("bundle_id") and info.get("profile_name")
    }
    if not mapping:
        raise SystemExit("ERROR: profiles JSON contained no bundle_id -> profile_name mappings")
    plist_data["signingStyle"] = "manual"
    plist_data["signingCertificate"] = signing_identity
    plist_data["provisioningProfiles"] = mapping
    plist_data["manageAppVersionAndBuildNumber"] = False

with out_path.open("wb") as fh:
    plistlib.dump(plist_data, fh, fmt=plistlib.FMT_XML, sort_keys=True)
PY

EXPORT_ARGS=(
  -exportArchive
  -archivePath "${ARCHIVE_PATH}"
  -exportPath "${EXPORT_DIR}"
  -exportOptionsPlist "${RENDERED_PLIST}"
)
if [[ -z "${PROFILES_JSON}" ]]; then
  EXPORT_ARGS+=(-allowProvisioningUpdates)
  if [[ -n "${API_KEY}" && -n "${API_ISSUER}" && -n "${API_KEY_PATH}" ]]; then
    EXPORT_ARGS+=(
      -authenticationKeyPath "${API_KEY_PATH}"
      -authenticationKeyID "${API_KEY}"
      -authenticationKeyIssuerID "${API_ISSUER}"
    )
  fi
fi

echo "[4/4] Exporting IPA with ExportOptions-AppStore.plist..."
xcodebuild "${EXPORT_ARGS[@]}"

IPA_PATH="$(find "${EXPORT_DIR}" -maxdepth 1 -name '*.ipa' | head -n 1)"
if [[ -z "${IPA_PATH}" || ! -f "${IPA_PATH}" ]]; then
  echo "ERROR: No .ipa produced in ${EXPORT_DIR}" >&2
  exit 1
fi

if [[ "$(basename "${IPA_PATH}")" != "LooperApp.ipa" ]]; then
  cp "${IPA_PATH}" "${EXPORT_DIR}/LooperApp.ipa"
  IPA_PATH="${EXPORT_DIR}/LooperApp.ipa"
fi

echo "Exported IPA: ${IPA_PATH}"
ls -lh "${IPA_PATH}"

if [[ "${DO_UPLOAD}" -eq 1 ]]; then
  KEYS_DIR="${TMP_WORK}/private_keys"
  mkdir -p "${KEYS_DIR}"
  chmod 700 "${KEYS_DIR}"
  cp "${API_KEY_PATH}" "${KEYS_DIR}/AuthKey_${API_KEY}.p8"
  chmod 600 "${KEYS_DIR}/AuthKey_${API_KEY}.p8"

  echo "Uploading ${IPA_PATH} to App Store Connect (TestFlight)..."
  API_PRIVATE_KEYS_DIR="${KEYS_DIR}" xcrun altool \
    --upload-app \
    --type ios \
    --file "${IPA_PATH}" \
    --apiKey "${API_KEY}" \
    --apiIssuer "${API_ISSUER}"
  echo "TestFlight upload completed."
fi
