# Looper 原生客户端（macOS + iOS）真机发布与 TestFlight 交付流水线（ERD & Runbook，v0）

- **状态：** 已落地（v0）
- **关联文档：**
  - [Looper Desktop 原生桌面工作台客户端 ERD](desktop-client-v0.zh-CN.md)
  - [Looper 移动端架构与 iOS 原生应用设计 ERD](mobile-ios-v0.zh-CN.md)
  - [桌面端快速上手与发布指南](../../../desktop/README.md)
  - [iOS 端开发与 TestFlight 发布指南](../../../mobile/ios/README.md)

---

## 1. 背景与目标

Looper 已具备 macOS 原生桌面工作台（`desktop/`，Electron + TypeScript）与 iOS 原生应用（`mobile/ios/`，SwiftUI + `LooperKit` Swift 6 Package）。在面向真实设备（macOS Gatekeeper / iPhone TestFlight）分发前，仍存在四类发布工程缺口：

1. **品牌图标资产缺失与合规校验**：macOS 打包缺少多分辨率 `.icns` 导致默认 Electron 图标与告警；iOS 缺少 `Assets.xcassets` 与 1024×1024 严格无 Alpha 通道（Opaque RGB）的 `AppIcon`，上传 App Store Connect 时会触发 `ITMS-90717` 拒收。
2. **macOS 签名、公证与 DMG 分发未闭环**：缺少 Hardened Runtime 权限声明（`entitlements.mac.plist`）、`afterSign` 公证钩子（`notarytool` + `stapler`）与一键 DMG/ZIP 构建脚本，无法兼顾「本地零证书免交互构建」与「Developer ID 正式签名公证发布」。
3. **桌面端缺少安全的应用内更新检查**：独立安装 `.dmg` 后，用户无法在菜单栏一键感知 GitHub Releases 新版本。
4. **iOS 缺少无交互真机 Archive 与 TestFlight 交付脚本**：缺少 `ITSAppUsesNonExemptEncryption=false` 出口合规声明、`ExportOptions-AppStore.plist.template` 模板，以及把 `xcodegen → 图标校验 → Release arm64 archive → IPA 导出 → altool 上传` 串联为单条命令的交付脚本。

**目标**：交付零外部版权依赖、零私有路径/密钥泄漏、可复现的 macOS + iOS 双端真机发布与 TestFlight 一键交付流水线。

---

## 2. 原创几何品牌图标流水线

### 2.1 生成方案与规范

采用纯 Python 标准库（`math` / `struct` / `zlib`）实现的解析有向距离场（SDF）渲染脚本 `desktop/scripts/generate-icons.py`，零第三方依赖，在任意环境可 100% 复现生成原创几何品牌图标：

- **视觉语言**：暖炭黑渐变底色（`#18181B` 系）+ 居中 G1 连续发光靛蓝至天青无限环徽标（`#6366F1 → #38BDF8`）及中心交织立体阴影。
- **产出资产**：
  1. `desktop/assets/icon.png`：1024×1024 8-bit RGBA（PNG `color_type=6`），包含标准 Apple HIG 圆角矩形（Squircle）轮廓、顶部微高光边与柔和外投影。
  2. `desktop/assets/icon.icns`：在 macOS 上经 `sips` + `iconutil` 打包完整 Retina 分辨率集合（16×16 至 512×512@2x / 1024×1024）。
  3. `mobile/ios/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png`：1024×1024 满幅 **严格不透明 8-bit RGB（PNG `color_type=2`，`hasAlpha=no`）**，由 iOS 系统在运行时裁切圆角，彻底避免 App Store Connect `ITMS-90717`（App Icon contains alpha channel）报错。

### 2.2 复现命令

```bash
python3 desktop/scripts/generate-icons.py
```

在非 macOS 主机上仅重新渲染 PNG 资产时可追加 `--skip-icns`。

---

## 3. macOS `Looper.app` 签名、公证、DMG 分发与应用内更新检查

### 3.1 打包与 Hardened Runtime 架构

- **`desktop/package.json`**：版本号 `0.2.0`，补全 `author` 与 `homepage`，提供：
  - `npm run pack:mac`：产出 `release/mac-arm64/Looper.app`（快速目录打包）；
  - `npm run dist:mac`：产出 `release/Looper-<version>-arm64.dmg` 与 `release/Looper-<version>-arm64-mac.zip`。
- **`desktop/build/entitlements.mac.plist`**：声明 Electron Hardened Runtime 必需权限：
  - `com.apple.security.cs.allow-jit`
  - `com.apple.security.cs.allow-unsigned-executable-memory`
  - `com.apple.security.cs.disable-library-validation`
  - `com.apple.security.network.client`
  - `com.apple.security.network.server`
- **`desktop/electron-builder.yml`**：配置 `mac.icon: assets/icon.icns`、`hardenedRuntime: true`、`gatekeeperAssess: false`、`entitlements` / `entitlementsInherit`、`afterSign: scripts/notarize.mjs`、`dmg.title: Looper`。默认保持 `mac.identity: null`，确保本地开发者无 Apple Developer 证书时仍可零报错构建本地测试 DMG/APP，不会触发 Keychain 弹窗。
- **`desktop/scripts/notarize.mjs`**：`electron-builder` `afterSign` 钩子：
  - 支持两组标准凭据（二选一）：
    - App Store Connect API Key：`APPLE_API_KEY` + `APPLE_API_KEY_ID` + `APPLE_API_ISSUER`；
    - Apple ID：`APPLE_ID` + `APPLE_APP_SPECIFIC_PASSWORD` + `APPLE_TEAM_ID`。
  - 当构建未签名（`identity: null` 且未传签名身份）或凭据缺失时，打印 `Skipping notarization: Apple Developer credentials not configured` 并以退出码 `0` 优雅跳过。
  - 当签名与凭据均齐备时，通过 `execFileSync`（零 Shell 字符串拼接）依次执行 `/usr/bin/ditto` 打包临时压缩包、`xcrun notarytool submit --wait` 提交公证，以及 `xcrun stapler staple` 装订公证票据。

### 3.2 应用内更新检查（In-App Update Checker）

- **核心模块**：`desktop/src/core/update-checker.ts`（单测 `desktop/src/core/update-checker.test.ts`）。
  - 请求 `https://api.github.com/repos/foolzzz/looper/releases/latest`，使用 `AbortController` 强制 8 秒超时上限，防止弱网挂起主进程。
  - 提供安全语义化版本比较 `compareVersions(a, b)`（支持 `v` 前缀、不等长段、`+build` 元数据及 `-alpha`/`-beta`/`-rc` 预发布版本排序）。
  - 返回 `{ updateAvailable, currentVersion, latestVersion, releaseUrl, notes }`。
  - 强校验 `isTrustedReleaseUrl(url)`：仅放行 `https://github.com/foolzzz/looper/...`（拒绝 HTTP、伪造域名、嵌入凭据、非 HTTPS 协议），异常时安全回退至 `https://github.com/foolzzz/looper/releases`。
- **菜单栏集成**：`desktop/src/main/main.ts` 在 macOS Menu Bar Tray 注册 **`检查更新…`** 菜单项，触发原生 `dialog.showMessageBox` 展示版本对比与更新摘要，点击 **「前往发布页」** 前再次通过 `isTrustedReleaseUrl` 校验再调用 `shell.openExternal`。

### 3.3 macOS 一键发布命令

```bash
cd desktop
npm install --no-package-lock --no-audit --no-fund

# 1. 本地自测 / 无证书 DMG + ZIP 构建（自动启用 NODE_USE_SYSTEM_CA=1）
bash scripts/release-macos.sh

# 2. 仅构建 Looper.app 目录（跳过 DMG/ZIP）
bash scripts/release-macos.sh --dir-only

# 3. 正式签名 + 公证发布（App Store Connect API Key 示例）
LOOPER_MAC_SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID1234)" \
APPLE_API_KEY=/path/to/AuthKey_XXXXXXXXXX.p8 \
APPLE_API_KEY_ID=XXXXXXXXXX \
APPLE_API_ISSUER=00000000-0000-0000-0000-000000000000 \
bash scripts/release-macos.sh
```

---

## 4. iOS `LooperApp` 真机 Archive 与 TestFlight 一键交付流水线

### 4.1 App Store Connect 合规清单

| 检查项 | 落点 | 作用 |
| --- | --- | --- |
| 1024×1024 严格不透明 RGB `AppIcon` | `mobile/ios/LooperApp/Assets.xcassets/AppIcon.appiconset/AppIcon-1024.png` + `Contents.json` | 满足 Xcode 14+ 单尺寸通用图标格式并避免 `ITMS-90717`（Alpha 通道拒收） |
| 全局品牌强调色 | `mobile/ios/LooperApp/Assets.xcassets/AccentColor.colorset/Contents.json` | 与 `project.yml` 中 `ASSETCATALOG_COMPILER_GLOBAL_ACCENT_COLOR_NAME: AccentColor` 对接 |
| 出口加密合规声明 | `mobile/ios/project.yml` (`ITSAppUsesNonExemptEncryption: false`) | 免除每次上传 TestFlight 都在 App Store Connect 手工填写出口合规问卷 |
| 三 Target Bundle ID 派生 | `ship-testflight.sh` 按主 `--bundle-id` 渲染临时 `project.yml`（主 App `<id>`、Share `<id>.share`、Widgets `<id>.widgets`），`keychain-access-groups` 使用 `$(AppIdentifierPrefix)$(PRODUCT_BUNDLE_IDENTIFIER)` | 避免 `xcodebuild` 命令行覆盖 `PRODUCT_BUNDLE_IDENTIFIER` 导致扩展与主 App 重名 |
| 生产 APNs 权限 | `ship-testflight.sh` 在签名 Archive 前将生成的 `LooperApp.entitlements` 设为 `aps-environment = production` | 保证 TestFlight Release 包接入生产 APNs 通道，且不污染 Git 跟踪文件 |
| ASC 自动 Profile 同步 | `mobile/ios/scripts/asc_provisioning.py`（纯 Python 标准库 + `/usr/bin/openssl`） | 基于 App Store Connect Team API Key（`.p8`）按证书序列号自动复用或重建 3 个 `IOS_APP_STORE` Provisioning Profile，并安装到本机目录供确定性 Manual 签名 |
| 导出配置模板 | `mobile/ios/ExportOptions-AppStore.plist.template` | 支持自动签名或显式 `signingStyle=manual` + `provisioningProfiles` 映射，预置 `method=app-store-connect`、`uploadSymbols=true` |

### 4.2 iOS 一键验证与 TestFlight 交付命令

```bash
cd mobile/ios

# 1. 无证书真机编译与归档验证（CI / 本机预检）
# 自动执行：AppIcon 1024x1024 Opaque RGB 校验 -> xcodegen generate ->
# Assets.xcassets 资源相位校验 -> Release generic/platform=iOS archive -> Info.plist 合规校验
bash scripts/ship-testflight.sh --verify-only

# 2. 签名归档并导出本地 LooperApp.ipa（不上传）
bash scripts/ship-testflight.sh \
  --team-id YOUR_TEAM_ID \
  --bundle-id dev.looper.ios \
  --build-number 42 \
  --output-dir /tmp/looper-ios-release

# 3. 确定性 Manual 签名（CI / 本机）：先用 ASC API 同步 3 个 App Store Profile，再归档并上传 TestFlight
python3 scripts/asc_provisioning.py \
  --bundle-id dev.looper.ios \
  --profile-type IOS_APP_STORE \
  --cert-serial YOUR_CERT_SERIAL_HEX \
  --api-key YOUR_ASC_KEY_ID \
  --api-issuer YOUR_ASC_ISSUER_UUID \
  --api-key-path /path/to/AuthKey_YOUR_ASC_KEY_ID.p8 \
  --output-json /tmp/looper-ios-profiles.json

bash scripts/ship-testflight.sh \
  --team-id YOUR_TEAM_ID \
  --bundle-id dev.looper.ios \
  --marketing-version 1.0.0 \
  --build-number 42 \
  --profiles-json /tmp/looper-ios-profiles.json \
  --api-key YOUR_ASC_KEY_ID \
  --api-issuer YOUR_ASC_ISSUER_UUID \
  --api-key-path /path/to/AuthKey_YOUR_ASC_KEY_ID.p8 \
  --upload
```

### 4.3 GitHub Actions TestFlight 自动化发布（`.github/workflows/ios-testflight.yml`）

- **安全隔离**：严格锁定在 GitHub Hosted Runner（`runs-on: macos-26`，自带 Xcode 26+ / iOS 26+ SDK），绝不使用自托管池（满足 `scripts/ci/check_phy_workflows.py` 零违规）；绑定受保护的 GitHub Environment `apple-release`（Deployment branches 仅放行 `main`），仅支持 `workflow_dispatch` 手动触发，最小权限 `permissions: contents: read`。
- **临时钥匙串与中间证书**：CI 步骤在 `$RUNNER_TEMP` 创建一次性钥匙串，导入 Xcode 内置的 Apple WWDR G3 中间证书（`AppleWWDRCA-2030.cer`）和 `IOS_DIST_CERT_P12_BASE64`（`security import -f pkcs12`），将其加入 `list-keychains` 并设置 `set-key-partition-list -S apple-tool:,apple:`，校验 `1 valid identities found` 后再归档。
- **必需 GitHub Environment Secrets（`apple-release`）**：
  - `APPLE_TEAM_ID`：10 位 Apple Developer Team ID
  - `APPLE_ASC_API_KEY_ID` / `APPLE_ASC_API_ISSUER_ID` / `APPLE_ASC_API_KEY_P8_BASE64`：App Store Connect Team API Key（需 `Admin` 角色以自动维护 Provisioning Profile）
  - `IOS_BUNDLE_ID`：主 App Bundle ID（默认 `dev.looper.ios`，自动派生 `.share` / `.widgets`）
  - `IOS_DIST_CERT_P12_BASE64` / `IOS_DIST_CERT_PASSWORD`：Apple Distribution `.p12` 证书及导出密码
- **防泄漏清理**：`if: always()` 步骤强制删除临时钥匙串、解码后的 `.p12`/`.p8` 与临时 Profile；支持 `dry_run=true` 只跑完整签名归档与导出校验、不上传 TestFlight。

### 4.4 独立 UDID 绑定（Ad Hoc）发布流水线（`.github/workflows/ios-udid-release.yml`）

- **职责分离**：`.github/workflows/ios-testflight.yml`（`iOS TestFlight Release`）专注 TestFlight 发布；`.github/workflows/ios-udid-release.yml`（`iOS UDID Release`）专注绑定 UDID 的 Ad Hoc 发布，两者使用各自独立的 `concurrency` 组，可独立或并行触发，并共用同一套底层脚本（`asc_provisioning.py`、`ship-testflight.sh`）与受保护的 `apple-release` Environment（仅放行 `main`）。
- **UDID 幂等同步与 Profile 自动重建**：`asc_provisioning.py sync-profiles --profile-type IOS_APP_ADHOC --udids-file ...` 从 `apple-release` 环境的 `IOS_ADHOC_UDIDS` Secret 读取设备清单（每行 `设备名=UDID`，支持 `#` 注释与 24→25 位标准化），自动对比 `GET /v1/devices` 仅对新设备调用 `POST /v1/devices` 注册，并校验 3 个 `IOS_APP_ADHOC` Profile 绑定的设备集合是否完全一致（变化时自动删除旧同名 Profile 重建）。CI 日志与输出 JSON 严格禁止打印明文 UDID。
- **Ad Hoc 导出与公开仓库防泄密交付**：`ship-testflight.sh --channel adhoc` 使用 `ExportOptions-AdHoc.plist.template`（`method=release-testing`）导出 `LooperApp-AdHoc.ipa`；因内嵌的 `embedded.mobileprovision` 明文包含注册设备 UDID 与开发者主体名，CI 使用 `IOS_ADHOC_ARCHIVE_PASSWORD` 通过 AES-256-CBC（PBKDF2 200,000 次迭代）加密为 `LooperApp-AdHoc-build-<N>.ipa.enc` 后再上传 GitHub Actions Artifact（保留 14 天）；本地解密后可通过 `xcrun devicectl device install app` 经 USB 直装真机。

---

## 5. 安全边界与发布纪律

1. **零敏感信息入库**：Apple Signing Certificate（`.p12`）、APNs / App Store Connect 私钥（`.p8`）、Team ID、Issuer ID、密码以及本机绝对路径均只通过环境变量或 CLI 参数在运行时传入，严禁提交到仓库。
2. **零命令注入**：公证脚本 `notarize.mjs` 全程使用 `execFileSync` 数组传参；iOS 上传脚本将 `.p8` 暂存于 `0700` 临时目录并在 `EXIT` trap 自动清理，不修改用户宿主机的 `~/.appstoreconnect`。
3. **构建产物不入库**：`desktop/node_modules/`、`desktop/release/`、`mobile/ios/Looper.xcodeproj`、`*.xcarchive`、`*.ipa` 与自动生成的 `Info.plist`/`LooperApp.entitlements` 均在 `.gitignore` 中隔离。
4. **验收门禁**：
   - `desktop/`：`npm run typecheck`、`npm test`、真机 `NODE_USE_SYSTEM_CA=1 bash scripts/release-macos.sh` 产出 `.app` 与 `.dmg` 且零图标/作者告警；
   - `mobile/ios/`：`LooperKit` `swift test` 全通过，且 `bash scripts/ship-testflight.sh --verify-only` 在 Xcode 下以 `generic/platform=iOS` 归档退出码 `0`。
