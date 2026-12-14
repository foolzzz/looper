# RFC：Looper 移动端架构与 iOS 原生应用设计（PRD & ERD，v0）

- **状态：** 已拍板（2026-12-12 确认架构方向：纯 SwiftUI iOS 17+ 原生应用 + TestFlight 内部测试分发 + 与客户端形态解耦的 Looper 后端移动端底座，为未来 Android 原生客户端预留统一 `/api/v1/` 契约）。
- **相关：**
  - [多模式接入与可选轻量 Relay RFC](looper-remote-access-v0.zh-CN.md)（直连优先、自签 TLS 指纹 Pin、零配置 Docker Relay 与多端点故障转移）
  - [操作者 API 认证 RFC](operator-api-auth-v0.zh-CN.md)（`operator-token` 本机限定与浏览器 Session 边界）
  - [全局消息路由与数字员工 RFC](global-message-routing-v0.zh-CN.md)（移动端主对话直连全局消息路由，提供统一管家体验）
  - [用户关卡 RFC](user-gate-v0.zh-CN.md)（人工 Gate 审批与短号回复）
  - [API 客户端操作者确认 & WorkAttention](../agent-system.md)（需要操作者确认的待办事件流）
- **总体架构：** [Agent System Architecture](../agent-system.md)（`## HTTP API` 与 `## Web Dashboard`）

---

## 第一部分：PRD（产品需求文档）

### 1. 背景与痛点

Looper 当前以桌面 Web Dashboard（`web/`）及飞书/Telegram 外部渠道作为主要入口，但在移动办公和离席场景下存在明显缺口：

1. **桌面网页在手机上体验割裂**：PWA（“添加到主屏幕”）在 iOS 上缺少原生转场/手势返回、Face ID + Keychain 凭据保护、灵动岛 Live Activities、系统分享菜单（Share Sheet）和可靠锁屏推送。
2. **远程接入与认证边界尚未面向移动 App 打通**：`looper serve` 默认只监听 `127.0.0.1:8767`，且 `operator-token` 仅允许从宿主机本地访问；移动端需要独立、可单设备吊销、仅在 HTTPS 下传输的设备级凭证，绝不能把宿主机 `operator-token` 拷贝进手机。
3. **后台挂起与实时审批缺口**：iOS 切后台约 30 秒后系统会中止 SSE 长连接；当后台任务触发 Gate 审批、Cost Hold、客户端确认或 Oncall 告警时，需要真 APNs 锁屏推送唤醒并在前台恢复后无感续传。

### 2. 产品目标与非目标

**目标：**
- **打造原生 iOS 旗舰体验（SwiftUI，iOS 17+）**：聚焦移动端最高频的 4 个场景——**统一管家对话（类 Grok App 体验）**、**活跃任务实时追踪**、**Gate / 确认卡片一键审批**、**多实例安全配对与状态速览**。
- **底座与客户端彻底解耦**：设备配对、单设备 Token 鉴权、SSE 断连增量恢复、Push Gateway 全部沉淀在 Looper 后端标准 HTTP/SSE 协议层，不绑死 iOS，未来扩展 Android（Kotlin Compose）时后端零返工。
- **零公网裸奔的安全远程连接**：客户端仅配置标准 `https://` Server URL，无缝兼容 **Cloudflare Tunnel（零 VPS、不占 iOS VPN 槽位）**、**Tailscale Serve（零域名私有组网）** 与可选 **自建 E2E Relay**。
- **面向小团队自用的零摩擦分发**：走 Apple Developer **TestFlight 内部测试（Internal Testing）**，最多 100 名成员、无需苹果人工审核、5–10 分钟安装更新、全量解锁 APNs / Live Activities / Share Extension / Keychain。

**非目标（v1 不做）：**
- 不把桌面端数十个低频系统配置表单（如复杂路由规则编辑器、模型价格表、Catalog 管理、高级工作流编辑器）搬进手机 App；复杂配置仍由桌面 Web Dashboard 完成。
- v1 不实现 Android 客户端 UI（保留 `platform = 'android'` 与 `push_provider = 'fcm'` 协议字段与后端抽象，待需要时直接接入）。
- 不允许在公网明文 HTTP 下接受设备 Token（仅本机 loopback 开发/模拟器调试豁免）。
- 不引入强依赖第三方中心云服务：APNs 推送由宿主机 Looper 使用 `.p8` Auth Key 直连 Apple APNs HTTP/2，无需额外部署中转推送服务器。

### 3. 核心用户场景

| 场景 | 触发方式 | 期望体验 |
| --- | --- | --- |
| **场景 1：首次扫码配对** | 桌面 Dashboard `Settings → Devices` 点「配对新设备」展示 60 秒一次性二维码 | iPhone 打开 App 扫码 → 换取独立设备 Token 并存入 Keychain（受 Face ID 保护）→ 3 秒内进入主界面；桌面端立即可见设备名称、系统版本与最近在线时间，可随时一键吊销 |
| **场景 2：统一管家对话** | 打开 App 默认进入「管家」Tab，直接文字、语音或图片提问 | 原生流式输出、Markdown 与代码块高亮、触觉反馈；后端经全局消息路由自动分派给最合适的数字员工，用户视角始终在跟同一个全能管家对话 |
| **场景 3：锁屏收到 Gate 推送并审批** | 后台任务触发人工 Gate / Cost Hold / API 客户端请求确认 | iPhone 收到真 APNs 推送（支持通知栏快捷动作「批准 / 拒绝」）；点击通知直达对应审批卡片，拇指区一键通过，1 秒内同步回宿主机任务继续推进 |
| **场景 4：切后台恢复与灵动岛进度** | 长任务运行中切去其他 App 或锁屏 | 锁屏/灵动岛 Live Activity 实时显示任务标题与当前阶段（如 `3/5 · Running tests`）；切回 App 时通过 `Last-Event-ID` 或轻量快照自动补齐断连期间的状态变化，无假死白屏 |
| **场景 5：系统分享直达管家** | 在飞书、Safari、GitHub 看到链接或截图，点 iOS 系统分享 → 选择 Looper | Share Extension 弹出轻量附言框，一键发送给 Looper 统一管家（自动路由至评审、排障或总管家） |
| **场景 6：多实例切换** | 同时维护公司开发机与家里 Mac 两台 Looper | 在「实例」Tab 一键切换当前连接的 Looper 实例，每个实例独立存储 Keychain Token 与推送绑定 |

### 4. 已拍板产品与技术决定（M-D1 – M-D10）

| # | 决定 | 理由 |
| --- | --- | --- |
| **M-D1** | **纯 SwiftUI（iOS 17+）原生客户端** + 独立 Swift Package（`LooperKit` 协议与状态层） | 主力使用场景在 iOS；SwiftUI 对 Live Activities / Share Extension / Keychain / 120Hz 滚动是一等公民，无跨端桥接维护成本，且 `LooperKit` 可在无 Xcode 的 CLI 环境通过 `swift test` 持续验证 |
| **M-D2** | **后端协议平台中立（为 Android 预留）** | `mobile_devices`、`mobile_pairing_codes`、`mobile_push_deliveries` 与 `/api/mobile/*`、`/api/v1/mobile_devices/*` 统一抽象 `platform`（`ios` / `android`）与 `push_provider`（`apns` / `apns_sandbox` / `fcm` / `none`） |
| **M-D3** | **传输层解耦，推荐默认 Cloudflare Tunnel，兼容 Tailscale Serve 与自建 Relay** | 手机仅认标准 `https://` URL；Cloudflare Tunnel 零 VPS 且不占用 iOS 唯一 VPN 槽位（不与代理软件冲突）；Tailscale 适合零域名私有组网 |
| **M-D4** | **独立设备凭证（`looper_dev_` 前缀）与 `operator-token` 严格隔离** | `operator-token` 永不离开宿主机且继续拒绝非本机请求；每台手机配独立 256-bit 随机 Token，数据库只存 SHA-256 摘要，支持单设备吊销与 `full` / `read_only` 权限分级 |
| **M-D5** | **60 秒一次性扫码配对 + 原子防重放** | 配对码 60s 过期、常量时间校验、单次兑换原子标记 `used_at` 并限流，防止截屏或暴力猜测 |
| **M-D6** | **远程访问强制 HTTPS 门禁** | 非 loopback 请求携带 `looper_dev_` Token 时，必须来自可信本地反向代理并声明 `X-Forwarded-Proto: https`（或直接 TLS 终止），拒绝明文公网 HTTP |
| **M-D7** | **SSE `Last-Event-ID` 断连增量补齐 + `resync_required` 兜底** | 应对 iOS 后台挂起断连：服务端维护有界内存环形缓冲（默认 500 条事件），重连时按序补发，超出缓冲窗口发送显式 `resync_required` 触发客户端拉取轻量快照 |
| **M-D8** | **宿主机直连 Apple APNs HTTP/2（`.p8` ES256 JWT）** | 复用仓库已有 `cryptography` 与 `httpx` 生态，免除额外推送中转服务器；支持按事件类型配置推送开关、静默免打扰与 `410 Unregistered` 自动清理失效 Token |
| **M-D9** | **TestFlight 内部测试作为默认分发通道** | 个人 Apple Developer 账号（$99/年）即可支持 100 人内测、零苹果人工审核、完整解锁 APNs 与扩展能力 |
| **M-D10** | **移动端信息架构严格聚焦 4 个高频 Tab** | `管家` / `工作台` / `待处理` / `实例与状态`；低频系统设置保留在 Web Dashboard，避免双端 UI 同步失控 |
| **M-D11** | **多用户/多实例采用「同主域不同一级子域名」+ 单 App 多实例配对** | 每台 Looper 宿主独立分配一级子域名（如 `alice-looper.example.com`、`office-looper.example.com`）并运行各自独立的 Cloudflare Tunnel：免付费通配证书、凭据与故障完全隔离、浏览器 Cookie/Origin 天然不互串；单台 iPhone 可扫码配对多台 Looper，APNs 载荷携带来源 `device_id` 实现跨实例通知自动切换跳转 |

---

## 第二部分：ERD（工程设计文档）

### 5. 总体系统架构

```mermaid
flowchart LR
    subgraph IOS["iOS Native App (SwiftUI + LooperKit)"]
        UI["4 Tabs: Manager / Work / Inbox / Server"]
        LA["Live Activities & Widgets"]
        SH["Share Extension"]
        KC["Keychain + Face ID"]
        NET["LooperKit (HTTPS + SSE Last-Event-ID)"]
        UI --> NET
        SH --> NET
        KC --> NET
    end

    subgraph TRANSPORT["Transport (Pluggable HTTPS)"]
        CF["Cloudflare Tunnel (Recommended, No VPS, No VPN Slot)"]
        TS["Tailscale Serve (Private WireGuard HTTPS)"]
    end

    subgraph HOST["Host Machine: looper serve (127.0.0.1:8767)"]
        AUTH["mobile_auth.py (looper_dev_ Bearer + HTTPS Check + Scope)"]
        API["HTTP /api/v1/* + /api/mobile/*"]
        SSE["Broadcaster Ring Buffer (Seq ID + Last-Event-ID)"]
        PG[("PostgreSQL: mobile_devices / mobile_pairing_codes / mobile_push_deliveries")]
        PUSH["mobile_push.py (Direct APNs HTTP/2 ES256)"]
        AUTH --> API
        API --> PG
        API --> SSE
        PG --> PUSH
    end

    APNS["Apple APNs (api.push.apple.com)"]

    NET -- "HTTPS + Bearer looper_dev_..." --> CF
    NET -. "or" .-> TS
    CF -- "loopback + X-Forwarded-Proto: https" --> AUTH
    TS -- "loopback + X-Forwarded-Proto: https" --> AUTH
    PUSH -- "HTTP/2 + ES256 .p8 JWT" --> APNS
    APNS -- "Push / Live Activity Update" --> IOS
    APNS -. "Live Activity" .-> LA
```

### 6. 数据模型与 PostgreSQL Schema（Phase M1 迁移）

新增增量迁移 `looper/db/migrations/mobile_devices.py`（`order = pending_order = 2650`，不修改或删除既有表列）：

#### 6.1 `mobile_devices`（已配对移动设备）

```sql
CREATE TABLE IF NOT EXISTS mobile_devices (
    device_id                 TEXT PRIMARY KEY,          -- 'dev-' + 12 hex
    name                      TEXT NOT NULL,             -- e.g. 'iPhone 16 Pro'
    platform                  TEXT NOT NULL CHECK (platform IN ('ios', 'android')),
    os_version                TEXT NOT NULL DEFAULT '',
    app_version               TEXT NOT NULL DEFAULT '',
    scope                     TEXT NOT NULL DEFAULT 'full'
                              CHECK (scope IN ('full', 'read_only')),
    token_hash                TEXT NOT NULL UNIQUE,      -- SHA-256 hex of 'looper_dev_<secret>'
    token_prefix              TEXT NOT NULL,             -- first 14 chars for visual identification
    push_provider             TEXT NOT NULL DEFAULT 'none'
                              CHECK (push_provider IN ('apns', 'apns_sandbox', 'fcm', 'none')),
    push_token                TEXT NULL,                 -- APNs hex device token or FCM token
    live_activity_tokens      JSONB NOT NULL DEFAULT '{}'::jsonb, -- {task_id: push_token}
    last_seen_at              TIMESTAMPTZ NULL,
    last_ip_hint              TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at                TIMESTAMPTZ NULL
);
CREATE INDEX IF NOT EXISTS idx_mobile_devices_active
    ON mobile_devices (revoked_at, created_at DESC);
```

#### 6.2 `mobile_pairing_codes`（60 秒一次性配对码）

```sql
CREATE TABLE IF NOT EXISTS mobile_pairing_codes (
    code_hash                 TEXT PRIMARY KEY,          -- SHA-256 hex of pairing code
    label                     TEXT NOT NULL DEFAULT '',
    scope                     TEXT NOT NULL DEFAULT 'full'
                              CHECK (scope IN ('full', 'read_only')),
    expires_at                TIMESTAMPTZ NOT NULL,
    used_at                   TIMESTAMPTZ NULL,
    used_device_id            TEXT NULL REFERENCES mobile_devices(device_id) ON DELETE SET NULL,
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_mobile_pairing_expires
    ON mobile_pairing_codes (expires_at);
```

#### 6.3 `mobile_push_deliveries`（推送去重与可观测日志）

```sql
CREATE TABLE IF NOT EXISTS mobile_push_deliveries (
    id                        BIGSERIAL PRIMARY KEY,
    device_id                 TEXT NOT NULL REFERENCES mobile_devices(device_id) ON DELETE CASCADE,
    event_kind                TEXT NOT NULL CHECK (
                                  event_kind IN ('gate_opened', 'client_confirm', 'cost_hold',
                                                 'task_completed', 'oncall_alert', 'test')
                              ),
    entity_id                 TEXT NOT NULL DEFAULT '',
    status                    TEXT NOT NULL CHECK (status IN ('sent', 'failed', 'skipped')),
    error_code                TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_mobile_push_dedup
    ON mobile_push_deliveries (device_id, event_kind, entity_id, created_at DESC);
```

### 7. 认证、配对与远程安全边界（`looper/agents/mobile_auth.py`）

1. **凭据隔离**：
   - `operator-token` 继续严格遵循 `operator_auth.py` 的 `NOT_LOCAL` 规则，不放宽到远程。
   - 移动设备 Token 固定前缀 `looper_dev_` + 32 字节 URL-safe 随机熵（256-bit），仅在兑换响应中明文返回一次，服务端仅存 `SHA-256` 摘要并以 `hmac.compare_digest` 校验。
2. **远程 HTTPS 强制校验**：
   - 当请求携带 `Authorization: Bearer looper_dev_...`：
     - 若连接来自宿主机 loopback 且无代理转发头（本机开发 / iOS Simulator）：允许；
     - 若连接经过本地反向代理（`cloudflared` / `tailscale serve`，peer 为 loopback 且携带 `X-Forwarded-Proto`）：**仅当 `X-Forwarded-Proto == "https"` 时允许**，否则返回 `403`（`https_required`）；
     - 若 `looper serve` 绑定非 loopback 地址且无 TLS：拒绝明文远程移动 Token。
3. **权限分级（`full` vs `read_only`）**：
   - `full`：等效于操作者身份访问所有工作台、对话、任务与 Gate 审批操作（但仍不能读取或导出宿主机 `operator-token`，且不能静默跳过高危二次确认）。
   - `read_only`：仅允许读取类与流订阅类 v1 操作（基于 `tests/operation_levels.json` 的操作级别表静态判定），任何写操作返回 `403`（`device_read_only`）。
4. **单次兑换防暴力与防重放**：
   - `POST /api/mobile/pair/exchange` 无需预认证，但受严格滑动窗口限流（默认每来源 IP 每分钟最多 10 次，连续失败触发退避）；
   - 数据库层单条原子 SQL `UPDATE mobile_pairing_codes SET used_at = NOW() WHERE code_hash = $1 AND used_at IS NULL AND expires_at > NOW() RETURNING *`，并发重放最多成功 1 次。
5. **即时吊销**：
   - `mobile_devices.revoke` 写入 `revoked_at = NOW()`，同步触发 `Broadcaster` 关闭属于该 `device_id` 的所有活跃 SSE 流，后续请求立即 `401`。

### 8. 接口契约（HTTP v1 / Mobile Endpoints / CLI）

#### 8.1 操作者管理面（`/api/v1/*`，`operator_only`，同步生成 `loopercli` 命令）

| Operation | 说明 |
| --- | --- |
| `mobile_devices.pair_create` | 生成 60s 一次性配对码与二维码载荷（`looper://pair?url=<encoded>&code=<code>`，默认读取配置的外部访问 URL，可手动覆盖） |
| `mobile_devices.list` | 列出所有已配对及已吊销设备（含 `platform`、`scope`、`push_provider`、`last_seen_at`） |
| `mobile_devices.update` | 重命名设备或调整 `scope`（`full` ↔ `read_only`） |
| `mobile_devices.revoke` | 立即吊销指定设备并断开其活跃 SSE 连接 |
| `mobile_push.status` | 查看 APNs 直连配置状态（是否已配 `.p8`、环境、近 24h 发送成功/失败计数；永不回显私钥内容） |
| `mobile_push.configure` | 配置 APNs `team_id`、`key_id`、`bundle_id`、`p8_key_path`（强制宿主机 `~/.looper/` 下 `0600` 权限校验）、`environment`（`production` / `sandbox`）及事件订阅开关 |
| `mobile_push.test` | 向指定设备发送一条测试推送（含 dry-run 支持） |

#### 8.2 移动设备端专属端点（`/api/mobile/*`）

| Endpoint | 鉴权 | 说明 |
| --- | --- | --- |
| `POST /api/mobile/pair/exchange` | 公开（配对码 + 限流） | 用一次性配对码换取 `device_id` 与 `device_token` |
| `GET /api/mobile/bootstrap` | `looper_dev_` | 一次请求返回移动端首屏最小快照（服务器版本、未决 Gate/Client Confirm 列表、活跃任务摘要、统一管家对话状态、当前 `event_seq`），减少移动弱网多往返 |
| `POST /api/mobile/push_token` | `looper_dev_` | 上报/刷新 APNs device token 或单任务 Live Activity push token |
| `POST /api/mobile/disconnect` | `looper_dev_` | 设备主动退出登录并自我吊销 |

#### 8.3 SSE 断连恢复协议（`looper/agents/broadcast.py` + `activity.py`）

- `Broadcaster` 为每条广播事件分配进程内单调递增 `seq`（附带 `server_epoch` 防止重启后序号冲突，格式 `<epoch>:<seq>`），写入有界环形缓冲（默认 `maxlen=500`）。
- SSE 输出增加标准 `id: <epoch>:<seq>\n` 字段。
- 客户端重连发送 `Last-Event-ID: <epoch>:<seq>`：
  - 若 `epoch` 匹配且 `seq` 仍在环形缓冲范围内：立即按序补发遗漏事件后接入实时流；
  - 若 `epoch` 不匹配（服务刚重启）或已掉出缓冲窗口：发送单条 `event: resync_required\ndata: {"reason": "..."}\n\n`，移动端收到后立即拉一次 `/api/mobile/bootstrap` 完成状态对齐。

### 9. APNs 直连推送设计（`looper/agents/mobile_push.py`）

- **认证**：使用仓库已有的 `cryptography` 对 Apple `.p8` ECDSA P-256 私钥签发 ES256 JWT（按 Apple 规范每 45 分钟缓存轮换，避免 `TooManyProviderTokenUpdates`）。
- **传输**：使用 `httpx.AsyncClient(http2=True)` 直连 `https://api.push.apple.com/3/device/<token>`（或 `api.sandbox.push.apple.com`）；HTTP/2 依赖 `h2` 作为轻量可选/标准依赖引入，未启用推送时不建立连接。
- **隐私最小化**：锁屏通知正文仅包含任务标题、状态摘要与短号（如 `Gate 待批 · MR !3198 评审跟进`），**绝不把敏感代码片段、日志原文或凭据放进 APNs payload**。
- **失败自愈**：收到 APNs `410 Unregistered` 或 `400 BadDeviceToken` 时，自动清空该设备的 `push_token` 并在 `mobile_push_deliveries` 记账，避免持续打无效请求。
- **推送去重**：同一 `(device_id, event_kind, entity_id)` 在冷却窗内不重复轰炸。

### 10. iOS 客户端工程结构（`mobile/ios/`）

```text
mobile/ios/
├── project.yml                  # XcodeGen 声明（iOS 17+, 主 App + LiveActivityWidget + ShareExtension）
├── LooperKit/                   # 纯 Swift Package（可在 macOS CLI 下直接 `swift test`）
│   ├── Package.swift
│   ├── Sources/LooperKit/
│   │   ├── Auth/                # ServerProfile, PairingClient, KeychainStore 协议
│   │   ├── Transport/           # HTTPClient, V1Error, SSEClient (Last-Event-ID + 指数退避)
│   │   ├── Models/              # BootstrapSnapshot, ChatMessage, TaskSummary, GateItem, ClientRequest
│   │   └── Store/               # Observable 状态容器（单向数据流 + 本地轻量缓存）
│   └── Tests/LooperKitTests/    # 配对、SSE 断连补齐、resync、Gate 审批模型单测
├── LooperApp/                   # SwiftUI 主应用（4 个核心 Tab）
│   ├── App/                     # LooperApp.swift, AppDelegate (APNs 注册与通知路由)
│   ├── Features/
│   │   ├── ManagerChat/         # 统一管家流式对话、Markdown/代码高亮、图片/文件/语音输入
│   │   ├── Workbench/           # 活跃任务卡片、步骤进度、长结果阅读器
│   │   ├── Inbox/               # Gate 审批 + Client Confirm + Cost Hold 一键处理
│   │   └── Servers/             # 二维码扫描配对、多实例切换、Face ID 锁、健康/配额速览
│   └── DesignSystem/            # 色彩、排版、震动反馈、统一卡片组件
├── LooperWidgets/               # Phase M3: 灵动岛 Live Activities + 锁屏小组件
└── LooperShareExtension/        # Phase M3: iOS 系统分享扩展（链接/文本/截图直发管家）
```

### 11. 安全与对抗威胁矩阵

| 威胁场景 | 防御措施 |
| --- | --- |
| 手机丢失或被他人拿到 | 设备 Token 存 iOS Keychain（`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`）+ 可选 Face ID 解锁；桌面端 `Settings → Devices` 一键吊销即刻断流 |
| 公共 Wi-Fi 中间人嗅探 | 远程接入强制 HTTPS（拒绝明文 HTTP + 移动 Token）；Tunnel/Tailscale 均使用 TLS 1.3 |
| 配对二维码被截屏转发 | 配对码 60 秒过期 + 原子单次消费 + 来源 IP 限流；成功配对后桌面端立即展示新设备名称与时间 |
| 公网扫描器探测 `/api/mobile/*` | `/api/mobile/pair/exchange` 严格限流且不暴露版本/用户名等指纹；其余端点无合法 Token 一律 `401`（无敏感错误细节） |
| 推送通道泄露敏感内容 | APNs 载荷只带标题/事件类型/ID，完整内容需 App 解锁后经 HTTPS 拉取 |
| 宿主机被提示词注入诱导读取 `.p8` 或伪造配对 | `.p8` 放宿主机 `~/.looper/`（`0600`）不进仓库；`mobile_devices.*` 全部 `operator_only`，子 agent 与 API client 一律 `403` |

### 12. 可观测性与监控

- **结构化边界日志**：`mobile_pair_exchange`（`outcome`, `device_id`, `platform`）、`mobile_auth_rejected`（`reason`: `revoked`/`read_only`/`https_required`/`invalid`）、`mobile_push_send`（`event_kind`, `status`, `apns_status`）——严禁记录明文 Token、配对码与消息内容。
- **指标与健康**：`mobile_push.status` 展示近 24h 推送成功率、活跃设备数、APNs 配置健康态；`loopercli system status` 在启用 APNs 但 `.p8` 不可读时输出明确 `warn` 与修复提示。

### 13. 分期实施与验证计划

#### Phase M1：后端移动端底座与桌面配对 UI（Looper 主仓）
- **交付**：
  1. PG 迁移 `mobile_devices.py`（`mobile_devices`、`mobile_pairing_codes`、`mobile_push_deliveries`）；
  2. `looper/agents/mobile_auth.py` + `http_server.py` 集成（`looper_dev_` 鉴权、HTTPS 门禁、`read_only` 强制、`/api/mobile/pair/exchange`、`/api/mobile/bootstrap`、`/api/mobile/push_token`、`/api/mobile/disconnect`）；
  3. `Broadcaster` 环形缓冲与 SSE `Last-Event-ID` / `resync_required`；
  4. `looper/agents/mobile_push.py`（APNs HTTP/2 ES256 直连推送与 Gate/Confirm/完成事件挂载）；
  5. `/api/v1/mobile_devices/*` & `/api/v1/mobile_push/*` + `loopercli` + 桌面 `Settings → Devices`（含二维码生成、60s 倒计时、设备管理与吊销、APNs 配置卡与 Cloudflare Tunnel / Tailscale 接入指引）。
- **验证**：全量单测与 PG 集成测试（覆盖配对防重放、明文 HTTP 拒绝、`read_only` 越权拒绝、吊销断流、SSE 断连补齐与 `resync_required`、APNs ES256 签发与 `410` 自动清理）、独立 `looper serve` + 无头浏览器检查 `Settings → Devices`。

#### Phase M2：SwiftUI iOS App v1（`mobile/ios/`）
- **交付**：
  1. `LooperKit` Swift Package（协议模型、扫码配对、Keychain 封装、SSE `Last-Event-ID` 引擎 + `swift test` 完整单测）；
  2. SwiftUI 主应用 4 个核心 Tab（统一管家对话、工作台任务、待处理 Gate/Confirm、多实例与扫码配对）+ APNs 点击深链跳转 + `project.yml`（XcodeGen 一键生成 `.xcodeproj`）；
  3. TestFlight 内部测试打包与上线清单文档。
- **验证**：`swift test` 全绿；Xcode 模拟器 / 真机联调本机 Looper 与 Cloudflare Tunnel，实测扫码配对、流式对话、断网恢复、锁屏 APNs 审批闭环。

#### Phase M3：iOS 原生进阶体验（v1.1）
- 灵动岛与锁屏 **Live Activities**（实时追踪后台任务步骤）；
- **Share Extension**（飞书/Safari/GitHub 一键分享链接与截图给管家）；
- 桌面小组件与 Siri / App Intents 语音快捷指令。
