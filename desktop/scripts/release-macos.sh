#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DESKTOP_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
REPO_ROOT="$(cd "${DESKTOP_DIR}/.." && pwd)"

DIR_ONLY=0
SKIP_TESTS=0
STANDALONE=1
REBUILD_RUNTIME=0
PG_PREFIX=""

usage() {
  cat <<'EOF'
Usage: bash scripts/release-macos.sh [OPTIONS]

Build Looper.app for macOS (arm64). Automatically sets NODE_USE_SYSTEM_CA=1.
By default builds the Standalone bundle (embeds Python + Looper backend + PostgreSQL).

Options:
  --dir-only         Build unpacked release/mac-arm64/Looper.app only (skip DMG/ZIP)
  --skip-tests       Skip running unit tests before packaging
  --standalone       Include embedded backend runtime-bundle (default)
  --thin             Build thin client without embedded backend runtime-bundle
  --rebuild-runtime  Force rebuilding desktop/build/runtime-bundle even if present
  --pg-prefix PATH   Pass local PostgreSQL prefix to build-standalone-runtime.py
  -h, --help         Show this help message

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
    --standalone)
      STANDALONE=1
      shift
      ;;
    --thin)
      STANDALONE=0
      shift
      ;;
    --rebuild-runtime)
      REBUILD_RUNTIME=1
      shift
      ;;
    --pg-prefix)
      PG_PREFIX="${2:-}"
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
npm run build:computer-use

BUILDER_ARGS=(--mac)
if [[ "${DIR_ONLY}" -eq 1 ]]; then
  BUILDER_ARGS+=(--dir --arm64)
else
  BUILDER_ARGS+=(dmg zip --arm64)
fi

if [[ "${STANDALONE}" -eq 1 ]]; then
  BUNDLE_DIR="${DESKTOP_DIR}/build/runtime-bundle"
  if [[ "${REBUILD_RUNTIME}" -eq 1 || ! -f "${BUNDLE_DIR}/manifest.json" ]]; then
    echo "Building standalone backend runtime bundle..."
    PY_ARGS=("${REPO_ROOT}/scripts/build-standalone-runtime.py" --output "${BUNDLE_DIR}")
    if [[ -n "${PG_PREFIX}" ]]; then
      PY_ARGS+=(--pg-prefix "${PG_PREFIX}")
    fi
    python3 "${PY_ARGS[@]}"
  else
    echo "Reusing existing standalone runtime bundle at ${BUNDLE_DIR}"
  fi
  BUILDER_ARGS+=(--config electron-builder.standalone.yml)
else
  echo "Building thin macOS client (without embedded runtime-bundle)..."
  BUILDER_ARGS+=(--config electron-builder.yml)
fi

SIGN_IDENTITY="${LOOPER_MAC_SIGN_IDENTITY:-${CSC_NAME:-}}"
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
