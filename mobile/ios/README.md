# Looper for iOS (`mobile/ios`)

Native SwiftUI iOS 17+ client and `LooperKit` Swift 6 protocol package for connecting your iPhone to one or more Looper instances over HTTPS, with real-time SSE streaming, Gate/Client Confirm approvals, Face ID + Keychain protection, and direct APNs push notifications.

## Project Layout

- `LooperKit/` — Pure Swift 6 Swift Package (`ServerProfile`, `PairingURI`, `TokenStore`, `LooperAPIClient`, `SSEStreamClient`, `LooperStore`, and unit tests). Builds and tests on macOS without requiring iOS Simulator.
- `LooperApp/` — SwiftUI iOS 17+ application with 4 tabs (`Manager`, `Workbench`, `Needs You`, `Servers`), AVFoundation QR scanner, APNs registration/deep-link routing, foreground resume resync, and optional Face ID lock.
- `project.yml` — [XcodeGen](https://github.com/yonaskolb/XcodeGen) specification that generates `Looper.xcodeproj`.

## 1. Running `LooperKit` Tests

With full Xcode installed:

```bash
cd mobile/ios/LooperKit
swift build
swift test
```

On a macOS host with only Command Line Tools (without Xcode.app installed):

```bash
cd mobile/ios/LooperKit
swift build
swift test --disable-xctest --enable-swift-testing \
  -Xswiftc -F -Xswiftc /Library/Developer/CommandLineTools/Library/Developer/Frameworks \
  -Xlinker -F -Xlinker /Library/Developer/CommandLineTools/Library/Developer/Frameworks \
  -Xlinker -rpath -Xlinker /Library/Developer/CommandLineTools/Library/Developer/Frameworks \
  -Xlinker -rpath -Xlinker /Library/Developer/CommandLineTools/Library/Developer/usr/lib
```

## 2. Opening in Xcode

Install XcodeGen once (`brew install xcodegen`), generate the project, and open it:

```bash
cd mobile/ios
xcodegen generate
open Looper.xcodeproj
```

Select your Apple Developer Team under **Signing & Capabilities** for the `LooperApp` target and update `PRODUCT_BUNDLE_IDENTIFIER` if using your own team's bundle ID (for example `com.yourteam.looper`).

## 3. Pairing & Connection Modes

Remote pairing strictly requires `https://` (`http://127.0.0.1` and `http://localhost` are allowed only for local iOS Simulator development). Looper iOS supports 5 flexible pairing and connection modes:

1. **QR Code Scan**: Scan the 60-second QR code from desktop **Settings → Devices** via `Servers → Scan Pairing QR Code`.
2. **Deep Link (`looper://pair?...`) & One-Tap Paste**: Tap a `looper://pair?url=...&code=...` link sent via chat/notes to open Looper directly into a confirmation sheet, or use **Paste Pairing Link or JSON** (`{"url": "...", "code": "..."}`) in the Servers tab.
3. **Local Network Discovery (Bonjour `_looper._tcp`)**: Nearby Looper hosts on the same LAN appear automatically inside the pairing sheet; tap a host to pre-fill its URL and enter only the pairing code.
4. **Direct Device Token (`looper_dev_...`)**: Switch to **Direct Token** in the connect sheet to enter a server URL and an existing `looper_dev_` token; Looper validates it against `GET /api/mobile/bootstrap`, stores it in Keychain, and activates immediately.
5. **Multi-Endpoint Auto-Failover**: Add alternate HTTPS URLs (for example, a Cloudflare Tunnel primary URL plus a Tailscale Serve or LAN HTTPS fallback URL) under **Servers → Endpoints & Auto-Failover**. Looper probes the primary URL first and automatically fails over on network/transport errors without ever masking `401`/`403` authentication errors.

### Option A: Cloudflare Tunnel (Recommended — no VPS, does not occupy the iOS VPN slot)

```bash
cloudflared tunnel --url http://127.0.0.1:8767
```

Use a named Cloudflare Tunnel bound to your domain (for example `https://looper.example.com`) for a stable URL, then open **Settings → Devices** in the Looper Dashboard to generate a 60-second pairing QR code.

### Option B: Tailscale Serve (Private WireGuard HTTPS, no public domain)

```bash
tailscale serve --bg http://127.0.0.1:8767
```

Tailscale provisions a `https://<machine>.<tailnet>.ts.net` endpoint automatically. Scan the pairing QR code from the Looper Dashboard on your iPhone while connected to your tailnet.

## 4. Distributing via TestFlight Internal Testing

Apple Developer **TestFlight Internal Testing** lets up to 100 team members install builds directly with **zero Apple manual review**, 90-day build validity, and full APNs / Keychain / Face ID support:

1. **Create App ID & Push Key in Apple Developer Portal**:
   - Enable **Push Notifications** on your App ID (`dev.looper.ios` or your custom bundle ID).
   - Under **Certificates, Identifiers & Profiles → Keys**, create an **Apple Push Notifications service (APNs)** key and download the `.p8` file. Note the **Key ID** and your **Team ID**.
2. **Configure APNs on your Looper host**:
   - Store the `.p8` key under `~/.looper/` with `chmod 600` (never commit it to git).
   - Configure `team_id`, `key_id`, `bundle_id`, `p8_key_path`, and `environment` (`production` for TestFlight / Release archives, `sandbox` for Xcode Debug runs) via Looper's `Settings → Devices` or `loopercli`.
3. **Archive & Upload**:
   - In Xcode, set `aps-environment` in `LooperApp/LooperApp.entitlements` to `production` for Release / TestFlight builds.
   - Choose **Product → Archive** → **Distribute App → App Store Connect → Upload**.
4. **Install via TestFlight**:
   - In App Store Connect → **TestFlight → Internal Testing**, add your internal testers. Builds become available to install in TestFlight within ~5–10 minutes after upload processing completes.
