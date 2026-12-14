# Looper Desktop 原生桌面工作台客户端（Option A: Electron + TypeScript）ERD

- 状态：已批准并落地（v1）
- 关联文档：
  - [docs/architecture/agent-system.md](../agent-system.md)
  - [docs/architecture/rfcs/looper-remote-access-v0.zh-CN.md](looper-remote-access-v0.zh-CN.md)
  - [docs/architecture/rfcs/provider-account-pool-v0.zh-CN.md](provider-account-pool-v0.zh-CN.md)
  - [docs/architecture/rfcs/desktop-ux-and-agent-ergonomics-v0.zh-CN.md](desktop-ux-and-agent-ergonomics-v0.zh-CN.md)

## 1. 背景与目标

Looper Web 工作台已覆盖多 Manager、Work 工作台、Gate 审批、Provider 多账号配额面板与任务编排，但长期在浏览器标签页中使用存在五类高频摩擦：

1. **窗口淹没与状态不可见**：浏览器数十个标签页并存时，很难第一时间察觉正在运行的任务数、新增等待审批的 Gate，或某 Provider 账号池即将触达配额阈值。
2. **本机访问需要手动登录**：每次新开浏览器或 Cookie 过期时仍需手动输入密码或运行 `looper dashboard` 唤起一次性登录链接。
3. **多实例切换割裂**：操作者常需在「本机 `looper serve`」与多台「远端 Direct TLS（自签证书）/ Relay 隧道」实例间切换，浏览器原生无法按实例管理独立自签证书指纹钉扎与 `looper_dev_` 令牌注入。
4. **缺少系统级快捷入口**：缺少类似 Spotlight 的随时呼出（`⌘⇧L` 主工作台 / `⌥Space` Quick-Ask 悬浮输入框）、macOS 菜单栏常驻与 Dock 角标提醒。
5. **无法从工作台直达本地编辑器/终端**：浏览器安全沙箱禁止直接拉起本机 Cursor / VS Code / Zed / Terminal / Finder 打开某个 Task 或 Step 的本地 Git Worktree 目录。

**目标**：在不重写 Web 工作台、不引入双份 UI 维护成本的前提下，交付原生桌面工作台客户端 `Looper Desktop`（macOS `Looper.app`），补齐系统级生命周期、多实例网络隔离、零密码本机接入与本地 Worktree 桥接。

## 2. 方案选型（Option A: Electron + TypeScript Workstation Shell）

| 维度 | Option A：Electron + TypeScript（推荐并采纳） | Option B：Tauri (Rust + WKWebView) | Option C：纯 PWA |
|---|---|---|---|
| 工具链与维护成本 | 与 `web/` 同为 TypeScript/Node 生态，零 Rust 门槛 | 需要 Rust/Cargo 工具链 | 零新增栈 |
| 自签证书指纹钉扎（DER SHA-256） | 原生 `session.setCertificateVerifyProc` 按 Partition 精确控制 | 需平台自定义 WebView 代理 | 不支持 |
| 多实例 Session 隔离与令牌注入 | `session.fromPartition('persist:looper-<id>')` + `webRequest` | 受限 | 不支持 |
| 菜单栏、Dock 角标、全局热键与 Worktree 拉起 | 完整原生支持 | 支持 | 缺失 |
| 与 Web 工作台复用 | `BaseWindow` + 双 `WebContentsView` 直接加载服务端真实 Origin，零 CORS / SSE 改造 | 需处理跨域或代理 | 复用 |

## 3. 核心架构设计

### 3.1 窗口与视图拓扑（`BaseWindow` + 双 `WebContentsView`）

```text
BaseWindow (titleBarStyle: "hidden", trafficLightPosition: { x: 14, y: 11 })
├── chromeView (WebContentsView, y=0, height=36px, file://shell.html)
│   ├── 左侧 76px 留空给 macOS 原生红绿灯 + 拖拽区 (-webkit-app-region: drag)
│   ├── 实例切换器（点击弹原生 macOS Menu.popup，避免 36px 裁切）
│   ├── 在线状态 / Running / Attention 徽章
│   ├── + Pair / Add Server（弹独立 480×420 模态 BrowserWindow）
│   ├── Quick Ask (⌥Space) & Reload & Local Service 控制菜单
│   └── 仅 Local 实例可见：打开目录/日志快捷菜单
└── workspaceView (WebContentsView, y=36, height=H-36, partition="persist:looper-<serverId>")
    ├── 直接加载活跃实例的真实 Origin (http://127.0.0.1:8767 或 https://remote...)
    ├── contextIsolation: true, nodeIntegration: false, sandbox: true
    └── preload-workspace.js 仅暴露最小只读/受限桥接 window.looperDesktop
```

> **为什么用 `Menu.popup()` 与独立配对弹窗而不是在 36px `chromeView` 内画 HTML 下拉菜单？**
> Electron 中 `WebContentsView` 会严格裁切超出其自身 `bounds` 的 DOM 元素。采用 macOS 原生 `Menu.buildFromTemplate(...).popup()` 和独立模态 `BrowserWindow`，既彻底规避裁切与层级遮挡，又获得原生 macOS 菜单手感。

### 3.2 本机零密码自动接入（Local Zero-Password Auto-Attach）

1. **发现服务地址**：主进程读取 `<runtime_root>/server-address.json`（`LOOPER_RUNTIME_ROOT` 优先，默认 `~/.looper`），规范化 `0.0.0.0` → `127.0.0.1`、`::` → `[::1]`；文件不存在时兜底 `http://127.0.0.1:8767`。
2. **严格读取 `operator-token`**：主进程使用 `fs.lstatSync` 检查 `<runtime_root>/operator-token`，拒绝软链、拒绝 `uid !== process.getuid()`、拒绝组/其他用户可读权限（`(mode & 0o077) !== 0`）。
3. **一次性登录换取 Cookie**：主进程直连本机 `POST /api/sign_in_link`（绕过系统 HTTP 代理，带 `Authorization: Bearer <operator-token>`），拿到 60 秒有效的 `{"path": "/login?code=..."}`，在 `workspaceView`（`persist:looper-local`）中直接导航至 `<baseUrl>/login?code=...`，由服务端种入原生 7 天 `HttpOnly` Session Cookie 并跳转至工作台首页。
4. **安全隔离**：`operator-token` 永远停留在 Electron 主进程内存，绝不暴露给任何 Renderer JS 或写入 `localStorage`。
5. **离线自恢复**：若本机 `looper serve` 未启动，自动展示内置 `offline.html`，提供「一键启动 Local Looper Service」「查看 `serve.log`」按钮，并每 3 秒自动重连。

### 3.3 多实例隔离、`looper://pair` 配对与 DER SHA-256 证书钉扎

- **存储格式**：`<userData>/servers.json`（权限 `0600`，临时文件 + `rename` 原子写），内置 `local` 实例 + 多个远端实例 `{ id, kind, name, url, altUrl?, certSha256?, authMode, encryptedTokenB64? }`。
- **URI Scheme 与配对流程**：
  - 应用注册系统级 `looper://` 协议（`app.setAsDefaultProtocolClient("looper")` + `open-url` / `second-instance` 事件）。
  - 解析 `looper://pair?url=...&code=...&alt=...&fp=sha256:...&name=...`（与 iOS v1.1 协议完全兼容）。
  - 执行 **Direct-First 800ms 探测**：优先尝试 `url`（带 `fp` 证书钉扎），不可达且存在 `alt` 时自动回退至 Relay 地址。
  - 调用 `POST /api/mobile/pair/exchange` 提交 `{ code, name, platform: "macos" | "windows" | "linux", os_version, app_version, push_provider: "none" }`（若对端为旧版 `v2.15.81` 服务端返回 `400`，自动以 `platform: "ios"` 重试一次保持向后兼容）。
  - 后端通过迁移 `2670`（`looper/db/migrations/desktop_paired_platforms.py`）将 `mobile_devices.platform` 约束扩展为 `('ios', 'android', 'macos', 'windows', 'linux')`，桌面端配对记录在 Settings → Paired Devices 中清晰可见且可随时吊销。
  - 获取的 `looper_dev_...` 令牌使用 Electron `safeStorage.encryptString`（macOS Keychain 加密）落盘；仅在该实例专属 Partition 的 `webRequest.onBeforeSendHeaders({ urls: [origin + "/api/*"] })` 中自动补全 `Authorization: Bearer <token>`。
- **自签证书指纹钉扎（Fail-Closed）**：
  - `verifyPinnedOrSystemCert` 规范化 `sha256:<hex_or_base64url>`，在 `partitionSession.setCertificateVerifyProc` 中对 `request.certificate.raw`（原始叶子证书 DER 字节）计算 SHA-256 并通过 `crypto.timingSafeEqual` 比对。
  - 若配置了 `certSha256`：仅指纹一致返回 `0`（信任），不匹配一律返回 `-2`（阻断）；未配置指纹时完全遵循系统 CA 校验结果（`chromiumVerificationResult === 0 ? 0 : -2`）。

### 3.4 macOS 菜单栏常驻、配额/Gate 监控与全局热键

- **后台常驻与轮询**：关闭主窗口仅隐藏而不退出（`Cmd+Q` 真正退出）。主进程每 15 秒向当前活跃实例调用 `POST /api/v1/system/overview` 与 `POST /api/v1/provider_pool/list`（容错旧服务端 `404`）：
  - 在 macOS Menu Bar `Tray` 展示活跃实例名、`Running / Attention / Ready` 任务计数、以及各 Provider 账号池的活跃账号数与最高窗口利用率（如 `agy: 2 active · max 42%`）。
  - 更新 `app.dock.setBadge(attention > 0 ? String(attention) : "")`。
  - 当 `attention` 计数较上次轮询增长时，触发原生 macOS `Notification`，点击通知直接聚焦主窗口。
- **全局快捷键**：
  - `⌘⇧L`（`CommandOrControl+Shift+L`）：随时唤起或隐藏 Looper 主工作台窗口。
  - `⌥Space`（`Alt+Space`）：在光标所在屏幕居中呼出无边框悬浮 `QuickAskWindow`，输入指令回车直接调用 `POST /api/v1/operator_chat/send`（`target: { kind: "manager" }`）发送给当前实例 Manager，`⌘↵` 发送并切回主工作台查看实时响应。

### 3.5 本地 Worktree 一键打开桥接（`window.looperDesktop`）

- `preload-workspace.ts` 仅暴露极小表面积：
  ```ts
  interface LooperDesktopBridge {
    isDesktop: true;
    getContext(): Promise<{ isLocalServer: boolean; serverId: string; serverName: string }>;
    listApps(): Promise<Array<{ id: string; label: string }>>;
    openPath(dirPath: string, appId?: string): Promise<{ ok: boolean; error?: string }>;
  }
  ```
- **双重安全门禁**：
  1. 主进程 IPC 处理器首先检查当前活跃实例是否为 `kind === "local"`，连接远端实例时一律拒绝调用。
  2. `worktree-opener.ts` 严格校验 `dirPath` 为无 NUL 字节、非 URL Scheme、真实存在的本地绝对目录（`fs.statSync(resolved).isDirectory()`），且 `appId` 必须在白名单集合内（自动探测本机已安装的 `Cursor` / `Visual Studio Code` / `Zed` / `Xcode` / `Ghostty` / `iTerm` / `Terminal` / `Finder`），全部通过 `child_process.execFile("/usr/bin/open", ...)` 启动，彻底杜绝命令注入。
- **Web 端渐进增强**：`web/src/lib/desktop-bridge.ts` + `web/src/components/task-workspaces.tsx` 仅在 `window.looperDesktop` 存在且 `isLocalServer === true` 时，在未删除的 Step Worktree 与 Task Workspace 卡片旁渲染紧凑的 `Open in <Editor>` 快捷按钮及应用选择器；在普通浏览器或远端实例下零额外 DOM 输出。

## 4. 目录结构与包归属

- `desktop/`：独立 Electron + TypeScript 桌面客户端包，并在 `looper/components.toml` 的 `[ignore].paths` 中与 `"mobile/**"` 并列登记。
- `looper/db/migrations/desktop_paired_platforms.py`（`order = pending_order = 2670`）与 `looper/db/mobile_devices.py`：扩展配对设备平台枚举。
- `web/src/lib/desktop-bridge.ts` 与 `web/src/components/task-workspaces.tsx`：渐进增强本地 Worktree 打开按钮。

## 5. 验收与自检标准

1. **核心模块单测（Vitest）**：`tls-pinning`（hex/base64url 指纹、匹配放行、篡改证书 Fail-Closed）、`local-auth`（`server-address.json` 解析、`0600` 与软链权限拒收、`/api/sign_in_link` 换取、overview/pool 汇总解析）、`server-store`（`looper://pair` 解析、Direct-First 800ms 探测与 Relay 回退、配对交换与旧版兼容回退）、`worktree-opener`（路径穿越/非法字符/非目录拒收、白名单与 `execFile` 参数断言）、`local-service` 全部通过。
2. **后端与迁移测试（pytest）**：`test_components.py`、`test_schema_migration_registry.py`、`test_mobile_devices_db.py`（含 `platform="macos"` 配对闭环）在独立临时 PostgreSQL 库通过。
3. **Web 单测与构建**：`task-workspaces.test.tsx` 覆盖普通浏览器、桌面连本机、桌面连远端三种场景，`tsc -b && vite build` 通过。
4. **真机 macOS arm64 打包与活体冒烟**：`electron-builder --mac --dir --arm64` 产出真实 `Looper.app`，并以 `--smoke-test` 启动连接本机运行中的 `looper serve`，验证真实 `/api/sign_in_link` 自动登录、工作台加载及实时概要轮询退出码 `0`。
