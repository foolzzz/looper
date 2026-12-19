# Looper Desktop (`desktop/`)

Native macOS desktop workstation client (`Looper.app`) for Looper, built with Electron + TypeScript. Features zero-password local server auto-attach, multi-server session isolation with DER SHA-256 certificate pinning, Menu Bar Tray with live status & provider pool utilization, global hotkeys (`Cmd+Shift+L`, `Alt+Space`), local worktree opening, and built-in GitHub Releases update checking.

## Prerequisites

- macOS (Apple Silicon `arm64`)
- Node.js 22+ and npm
- Python 3 (only needed when regenerating brand icons)

## 1. Local Development & Tests

```bash
cd desktop
NODE_USE_SYSTEM_CA=1 npm install --no-package-lock --no-audit --no-fund
npm run typecheck
npm test
npm start
```

## 2. Regenerating Brand Icons

Original geometric icons are generated reproducibly with pure Python standard library rendering (plus macOS `sips` / `iconutil` for `.icns`):

```bash
python3 desktop/scripts/generate-icons.py
```

This updates:
- `desktop/assets/icon.png` (1024x1024 RGBA macOS squircle)
- `desktop/assets/icon.icns` (multi-resolution macOS icon bundle)
- `mobile/ios/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png` (1024x1024 strictly opaque RGB for iOS / App Store Connect)

## 3. Building & Distributing for macOS

### Local Unsigned DMG + ZIP Build (Standalone & Thin)

By default `scripts/release-macos.sh` builds the **Standalone** `Looper.app` (embedding relocatable Python 3.11, Looper backend, and a pruned/relocated PostgreSQL server under `Contents/Resources/runtime-bundle/`). It produces `release/mac-arm64/Looper.app`, `release/Looper-0.2.0-arm64.dmg`, and `release/Looper-0.2.0-arm64-mac.zip` without requiring an Apple Developer certificate:

```bash
cd desktop
bash scripts/release-macos.sh
```

Useful build options:

```bash
# Unpacked Standalone Looper.app only (skip DMG/ZIP)
bash scripts/release-macos.sh --dir-only

# Use a local Homebrew PostgreSQL prefix instead of downloading pinned PG binaries
bash scripts/release-macos.sh --pg-prefix /opt/homebrew/opt/postgresql@18

# Build the thin desktop shell (connects to an external local or remote server)
bash scripts/release-macos.sh --thin
```

To run the isolated end-to-end Standalone smoke test (boots embedded PostgreSQL + `looper serve` inside a throwaway `HOME` with spaces, verifies `/api/sign_in_link` and `/api/v1/system/overview`, and cleans up without touching `~/.looper` or `~/Library/LaunchAgents`):

```bash
release/mac-arm64/Looper.app/Contents/MacOS/Looper --standalone-smoke-test
```

### Signed & Notarized Production Release

Configure a **Developer ID Application** signing identity plus either **App Store Connect API Key** or **Apple ID + App-Specific Password** credentials. The `afterSign` hook (`scripts/notarize.mjs`) automatically runs `xcrun notarytool submit --wait` and `xcrun stapler staple`:

```bash
cd desktop
LOOPER_MAC_SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID1234)" \
APPLE_API_KEY=/path/to/AuthKey_XXXXXXXXXX.p8 \
APPLE_API_KEY_ID=XXXXXXXXXX \
APPLE_API_ISSUER=00000000-0000-0000-0000-000000000000 \
bash scripts/release-macos.sh
```

Alternative Apple ID authentication:

```bash
cd desktop
LOOPER_MAC_SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID1234)" \
APPLE_ID="you@example.com" \
APPLE_APP_SPECIFIC_PASSWORD="xxxx-xxxx-xxxx-xxxx" \
APPLE_TEAM_ID="TEAMID1234" \
bash scripts/release-macos.sh
```

| Environment Variable | Purpose |
| --- | --- |
| `NODE_USE_SYSTEM_CA=1` | Automatically enabled by `scripts/release-macos.sh` for corporate/custom TLS environments |
| `LOOPER_MAC_SIGN_IDENTITY` / `CSC_NAME` | Overrides `mac.identity` to sign with a Developer ID Application certificate |
| `CSC_LINK` / `CSC_KEY_PASSWORD` | Standard `electron-builder` `.p12` certificate inputs for CI |
| `APPLE_API_KEY`, `APPLE_API_KEY_ID`, `APPLE_API_ISSUER` | App Store Connect API Key notarization credentials (preferred for CI) |
| `APPLE_ID`, `APPLE_APP_SPECIFIC_PASSWORD`, `APPLE_TEAM_ID` | Apple ID notarization credentials |

## 4. In-App Update Checking

Click **检查更新…** in the macOS Menu Bar Tray to query `https://api.github.com/repos/foolzzz/looper/releases/latest` (8-second timeout, strict URL validation to `https://github.com/foolzzz/looper/...`) and open the official release page in your browser when a newer version is available.

For full architectural details, see [docs/architecture/rfcs/native-clients-release-and-testflight-v0.zh-CN.md](../docs/architecture/rfcs/native-clients-release-and-testflight-v0.zh-CN.md).
