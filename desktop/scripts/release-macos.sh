#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

DIR_ONLY=0
SKIP_TESTS=0

usage() {
  cat <<'EOF'
Usage: bash scripts/release-macos.sh [OPTIONS]

Build Looper.app for macOS (arm64). Automatically sets NODE_USE_SYSTEM_CA=1.

Options:
  --dir-only    Build unpacked release/mac-arm64/Looper.app only (skip DMG/ZIP)
  --skip-tests  Skip running unit tests before packaging
  -h, --help    Show this help message

Signing & Notarization Environment Variables (optional):
  LOOPER_MAC_SIGN_IDENTITY  Developer ID Application signing identity override
  CSC_NAME                  Standard electron-builder signing identity override
  CSC_LINK                  Base64 or file path to .p12 signing certificate
  APPLE_ID / APPLE_APP_SPECIFIC_PASSWORD / APPLE_TEAM_ID
  APPLE_API_KEY / APPLE_API_KEY_ID / APPLE_API_ISSUER
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir-only)
      DIR_ONLY=1
      shift
      ;;
    --skip-tests)
      SKIP_TESTS=1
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

export NODE_USE_SYSTEM_CA=1

cd "${DESKTOP_DIR}"

if [[ ! -f "assets/icon.icns" ]]; then
  echo "assets/icon.icns not found; generating brand icons..."
  python3 scripts/generate-icons.py
fi

if [[ "${SKIP_TESTS}" -eq 0 ]]; then
  npm test
fi

npm run build

SIGN_IDENTITY="${LOOPER_MAC_SIGN_IDENTITY:-${CSC_NAME:-}}"
BUILDER_ARGS=(--mac)
if [[ "${DIR_ONLY}" -eq 1 ]]; then
  BUILDER_ARGS+=(--dir --arm64)
else
  BUILDER_ARGS+=(dmg zip --arm64)
fi

if [[ -n "${SIGN_IDENTITY}" ]]; then
  echo "Signing macOS build with configured Developer ID identity..."
  BUILDER_ARGS+=("-c.mac.identity=${SIGN_IDENTITY}")
elif [[ -n "${CSC_LINK:-}" ]]; then
  echo "Signing macOS build with CSC_LINK certificate..."
  BUILDER_ARGS+=("-c.mac.identity=")
else
  echo "Building unsigned local macOS artifact (set LOOPER_MAC_SIGN_IDENTITY or CSC_NAME to sign)..."
fi

npx electron-builder "${BUILDER_ARGS[@]}"

echo ""
echo "Built macOS artifacts under ${DESKTOP_DIR}/release:"
ls -lh "${DESKTOP_DIR}/release"
