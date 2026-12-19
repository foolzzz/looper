#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IOS_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
ICON_PATH="${IOS_DIR}/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png"
APPSTORE_TEMPLATE="${IOS_DIR}/ExportOptions-AppStore.plist.template"
ADHOC_TEMPLATE="${IOS_DIR}/ExportOptions-AdHoc.plist.template"
ASC_SCRIPT="${SCRIPT_DIR}/asc_provisioning.py"

VERIFY_ONLY=0
DO_UPLOAD=0
CHANNEL="testflight"
TEAM_ID=""
BUNDLE_ID=""
MARKETING_VERSION=""
BUILD_NUMBER=""
PROFILES_JSON=""
ADHOC_PROFILES_JSON=""
SIGNING_IDENTITY="Apple Distribution"
API_KEY=""
API_ISSUER=""
API_KEY_PATH=""
OUTPUT_DIR=""
INSTALL_USB_DEVICE=""

usage() {
  cat <<'EOF'
Usage:
  bash scripts/ship-testflight.sh --verify-only
  bash scripts/ship-testflight.sh --team-id <TEAM_ID> [OPTIONS]

Build, archive, export (TestFlight and/or Ad Hoc UDID), and optionally upload LooperApp (iOS arm64).

Modes & Options:
  --verify-only                   Generate Xcode project, validate 1024x1024 opaque RGB AppIcon,
                                  and run an unsigned Release archive for generic/platform=iOS.
  --channel <MODE>                Export channel: testflight (default), adhoc, or both.
  --team-id <TEAM_ID>             Apple Developer Team ID (required for signed archive/export).
  --bundle-id <BUNDLE_ID>         Override main app Bundle ID (default: dev.looper.ios);
                                  automatically derives <id>.share and <id>.widgets for extensions.
  --marketing-version <X.Y.Z>     Override MARKETING_VERSION (CFBundleShortVersionString) across all targets.
  --build-number <N>              Override CURRENT_PROJECT_VERSION (CFBundleVersion) across all targets.
  --profiles-json <PATH>          App Store profiles JSON from asc_provisioning.py sync-profiles
                                  (used for TestFlight Manual signing).
  --adhoc-profiles-json <PATH>    Ad Hoc profiles JSON from asc_provisioning.py sync-profiles
                                  (used for release-testing Ad Hoc Manual signing).
  --signing-identity <NAME>       Code signing identity for Manual signing (default: Apple Distribution).
  --api-key <KEY_ID>              App Store Connect API Key ID (required with --upload).
  --api-issuer <ISSUER_ID>        App Store Connect Issuer UUID (required with --upload).
  --api-key-path <PATH.p8>        Path to AuthKey_<KEY_ID>.p8 private key (required with --upload).
  --output-dir <DIR>              Directory to keep exported .xcarchive and .ipa files.
  --upload                        Upload exported App Store IPA to TestFlight via xcrun altool.
  --install-usb <UDID>            Install exported Ad Hoc IPA directly to a USB-connected iPhone via devicectl.
  -h, --help                      Show this help message.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --channel)
      CHANNEL="${2:-}"
      shift 2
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
    --adhoc-profiles-json)
      ADHOC_PROFILES_JSON="${2:-}"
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
    --install-usb)
      INSTALL_USB_DEVICE="${2:-}"
      shift 2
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

case "${CHANNEL}" in
  testflight|adhoc|both) ;;
  *)
    echo "ERROR: Invalid --channel '${CHANNEL}'; expected testflight, adhoc, or both." >&2
    exit 2
    ;;
esac

DO_TESTFLIGHT=0
DO_ADHOC=0
if [[ "${CHANNEL}" == "testflight" || "${CHANNEL}" == "both" ]]; then
  DO_TESTFLIGHT=1
fi
if [[ "${CHANNEL}" == "adhoc" || "${CHANNEL}" == "both" ]]; then
  DO_ADHOC=1
fi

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
  if [[ -n "${ADHOC_PROFILES_JSON}" && ! -f "${ADHOC_PROFILES_JSON}" ]]; then
    echo "ERROR: Ad Hoc profiles JSON file not found: ${ADHOC_PROFILES_JSON}" >&2
    exit 1
  fi
  if [[ "${DO_UPLOAD}" -eq 1 && "${DO_TESTFLIGHT}" -eq 0 ]]; then
    echo "ERROR: --upload requires --channel testflight or --channel both." >&2
    exit 2
  fi
  if [[ -n "${INSTALL_USB_DEVICE}" && "${DO_ADHOC}" -eq 0 ]]; then
    echo "ERROR: --install-usb requires --channel adhoc or --channel both." >&2
    exit 2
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

# Choose which profiles JSON drives the initial archive signing (App Store if available, else Ad Hoc).
ARCHIVE_PROFILES_JSON="${PROFILES_JSON}"
if [[ -z "${ARCHIVE_PROFILES_JSON}" && -n "${ADHOC_PROFILES_JSON}" ]]; then
  ARCHIVE_PROFILES_JSON="${ADHOC_PROFILES_JSON}"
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
  if [[ -n "${ARCHIVE_PROFILES_JSON}" ]]; then
    RENDER_ARGS+=(--profiles-json "${ARCHIVE_PROFILES_JSON}")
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

ARCHIVE_ARGS=(
  -project "${IOS_DIR}/Looper.xcodeproj"
  -scheme LooperApp
  -configuration Release
  -destination "generic/platform=iOS"
  -archivePath "${ARCHIVE_PATH}"
)

if [[ -z "${ARCHIVE_PROFILES_JSON}" ]]; then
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

echo "[3/4] Running signed Release archive for Team ${TEAM_ID} (channel=${CHANNEL})..."
xcodebuild "${ARCHIVE_ARGS[@]}"

render_export_plist() {
  local template_path="$1"
  local out_path="$2"
  local profiles_json_arg="$3"
  local mode="$4"

  if [[ ! -f "${template_path}" ]]; then
    echo "ERROR: Missing export options template: ${template_path}" >&2
    exit 1
  fi

  python3 - "${template_path}" "${out_path}" "${TEAM_ID}" "${profiles_json_arg}" "${SIGNING_IDENTITY}" "${mode}" <<'PY'
import json
import plistlib
import sys
from pathlib import Path

template_path = Path(sys.argv[1])
out_path = Path(sys.argv[2])
team_id = sys.argv[3]
profiles_json_arg = sys.argv[4]
signing_identity = sys.argv[5]
mode = sys.argv[6]

raw = template_path.read_text(encoding="utf-8").replace("__TEAM_ID__", team_id)
plist_data = plistlib.loads(raw.encode("utf-8"))
plist_data["teamID"] = team_id
if mode == "appstore":
    plist_data["destination"] = "export"

if profiles_json_arg:
    payload = json.loads(Path(profiles_json_arg).read_text(encoding="utf-8"))
    targets = payload.get("targets") or {}
    mapping = {
        str(info["bundle_id"]): str(info["profile_name"])
        for info in targets.values()
        if info.get("bundle_id") and info.get("profile_name")
    }
    if not mapping:
        raise SystemExit(f"ERROR: profiles JSON ({profiles_json_arg}) contained no bundle_id -> profile_name mappings")
    plist_data["signingStyle"] = "manual"
    plist_data["signingCertificate"] = signing_identity
    plist_data["provisioningProfiles"] = mapping
    if mode == "appstore":
        plist_data["manageAppVersionAndBuildNumber"] = False

with out_path.open("wb") as fh:
    plistlib.dump(plist_data, fh, fmt=plistlib.FMT_XML, sort_keys=True)
PY
}

export_from_archive() {
  local export_dir="$1"
  local rendered_plist="$2"
  local profiles_json_arg="$3"
  local target_ipa_name="$4"

  mkdir -p "${export_dir}"
  local export_args=(
    -exportArchive
    -archivePath "${ARCHIVE_PATH}"
    -exportPath "${export_dir}"
    -exportOptionsPlist "${rendered_plist}"
  )
  if [[ -z "${profiles_json_arg}" ]]; then
    export_args+=(-allowProvisioningUpdates)
    if [[ -n "${API_KEY}" && -n "${API_ISSUER}" && -n "${API_KEY_PATH}" ]]; then
      export_args+=(
        -authenticationKeyPath "${API_KEY_PATH}"
        -authenticationKeyID "${API_KEY}"
        -authenticationKeyIssuerID "${API_ISSUER}"
      )
    fi
  fi

  xcodebuild "${export_args[@]}"

  local ipa_path
  ipa_path="$(find "${export_dir}" -maxdepth 1 -name '*.ipa' | head -n 1)"
  if [[ -z "${ipa_path}" || ! -f "${ipa_path}" ]]; then
    echo "ERROR: No .ipa produced in ${export_dir}" >&2
    exit 1
  fi
  if [[ "$(basename "${ipa_path}")" != "${target_ipa_name}" ]]; then
    cp "${ipa_path}" "${export_dir}/${target_ipa_name}"
  fi
  ls -lh "${export_dir}/${target_ipa_name}"
}

echo "[4/4] Exporting IPA artifact(s) for channel=${CHANNEL}..."

if [[ "${DO_TESTFLIGHT}" -eq 1 ]]; then
  EXPORT_DIR="${WORK_OUT}/export"
  RENDERED_APPSTORE_PLIST="${TMP_WORK}/ExportOptions-AppStore.plist"
  render_export_plist "${APPSTORE_TEMPLATE}" "${RENDERED_APPSTORE_PLIST}" "${PROFILES_JSON}" "appstore"
  echo "Exporting App Store / TestFlight IPA..."
  export_from_archive "${EXPORT_DIR}" "${RENDERED_APPSTORE_PLIST}" "${PROFILES_JSON}" "LooperApp.ipa"
  IPA_PATH="${EXPORT_DIR}/LooperApp.ipa"
  echo "Exported TestFlight IPA: ${IPA_PATH}"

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
fi

if [[ "${DO_ADHOC}" -eq 1 ]]; then
  ADHOC_EXPORT_DIR="${WORK_OUT}/export-adhoc"
  RENDERED_ADHOC_PLIST="${TMP_WORK}/ExportOptions-AdHoc.plist"
  render_export_plist "${ADHOC_TEMPLATE}" "${RENDERED_ADHOC_PLIST}" "${ADHOC_PROFILES_JSON}" "adhoc"
  echo "Exporting Ad Hoc (release-testing) IPA..."
  export_from_archive "${ADHOC_EXPORT_DIR}" "${RENDERED_ADHOC_PLIST}" "${ADHOC_PROFILES_JSON}" "LooperApp-AdHoc.ipa"
  ADHOC_IPA_PATH="${ADHOC_EXPORT_DIR}/LooperApp-AdHoc.ipa"
  echo "Exported Ad Hoc IPA: ${ADHOC_IPA_PATH}"

  if [[ -n "${INSTALL_USB_DEVICE}" ]]; then
    echo "Installing ${ADHOC_IPA_PATH} to USB device via devicectl..."
    xcrun devicectl device install app --device "${INSTALL_USB_DEVICE}" "${ADHOC_IPA_PATH}"
    echo "USB installation completed."
  fi
fi
