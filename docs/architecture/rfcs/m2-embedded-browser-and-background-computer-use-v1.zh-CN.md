# ERD: Looper M2（v2.16.1）AI-Native 感知与行动面——Worktree 内置共享浏览器 + 真后台不抢焦点 Computer Use

- **状态**：已定稿，可供 4 条零重叠并行轨道直接进入编码
- **目标版本**：`v2.16.1`（M2）
- **基线提交**：`origin/main`（`5260b0eb1`，最新数据库迁移 `2860: contract_gates_and_decision_ledger`）
- **适用范围**：
  - **Track A**：Desktop/Web 内置共享浏览器 Tab（Electron `WebContentsView` + 隔离 `session.fromPartition` + 多 Profile 与按域名 Chrome Cookie 一键导入/刷新 + Web 端共享视图/截图流降级）
  - **Track B**（Migration `2870`）：AI-Native 页面感知与全栈自验协议（`looper browser` 统一 CLI + `/api/v1/browser/*` 控制面 + `@eN` AX Snapshot 优先 + `console`/`network`/`intercept`/整页截图/`expect_url` + 100% `untrusted fence` + 全栈自验闭环）
  - **Track C**（Migration `2880`）：页面元素批注回流（Page Annotations：点选/框选采集 CSS/AX 选择器、局部截图、URL、视口坐标与批注意见，持久化 `browser_tab_annotations` 并一键注入当前 Worktree 活跃 Worker 会话）
  - **Track D**：真后台不抢焦点 Mode C Computer Use 实盘打通（现有能力与缺口盘点 + 稳定签名 `com.looper.desktop` Aqua LaunchAgent 与 `looper desktop doctor` + 后台 AX `get_app_state` / `CGEvent.postToPid` 窗口级投递 / `wait` 原语 + 工具优先级契约 + 默认关闭门控）

---

## 1. 背景、代码实证盘点与核心设计原则

### 1.1 现状实证盘点（基于 `origin/main` 代码核查）

| 能力域 | 现有代码实证 | M2 待补齐的核心缺口 |
| --- | --- | --- |
| **Electron 桌面端视图与隔离** | `desktop/package.json` 已使用 Electron `45.6.1`；`desktop/src/main/main.ts` 已使用 `WebContentsView`（`chromeView` / `workspaceView` / `offlineStatusView`）与 `session.fromPartition("persist:looper-<serverId>")`；`desktop/src/preload/preload-workspace.ts` 已暴露 `window.looperDesktop`（含 `desktopService`、`terminal`、`popOutWindow`、`onRealtimeEvent`）。 | 缺少按 Worktree / Session 绑定的内置共享浏览器 `WebContentsView` 管理器、多 Browser Profile 隔离分区（`persist:looper-browser-<profileId>`）、分屏区域坐标联动（人机同屏随时手动接管），以及 Web 非桌面端访问时的共享视图/截图流降级控制栏。 |
| **受控 Cookie 导入** | `looper/agents/browser_cookie_import.py` 与 `looper/agents/v1_domains/browser_cookies.py` 已实现显式非通配 `allowed_domains` 校验、防跨站泄露、`0o600` 按域名落盘（`<runtime_root>/browser/cookies/<domain>.json`）及脱敏元数据列表，不回显原始 Cookie 值。 | 仅支持手工粘贴 JSON 载荷导入，缺少从本机系统 Chrome（只读 SQLite 副本 + macOS Keychain 安全解密，绝不触碰用户日常 Chrome 窗口）按指定域名一键导入/刷新到隔离 Profile 分区的受控闭环。 |
| **浏览器工具面与驱动** | `looper/agents/browser/` 已具备 12 个类型化工具（`browser_open`、`browser_navigate`、`browser_snapshot` 含增量 `delta`、`browser_extract_text`、`browser_screenshot`、`browser_follow_link`、`browser_click`、`browser_fill`、`browser_select`、`browser_press`、`browser_close`、`browser_status`）、`fence_web_content` 不可信内容围栏、`/api/v1/browser/*`（12 个浏览器端点 + 3 个桌面端点 + 4 个 Cookie 导入端点）以及 Migration `2210`（`browser_profiles` / `browser_sessions` / `browser_actions`）。 | 1) `looper/cli.py` 尚无统一的 `looper browser` 子命令面；<br>2) `BrowserDriver`（`driver.py` / `playwright_driver.py`）缺少原生 `console` 日志采集、`network` 请求/响应采集、请求拦截（`intercept`）、`full_page` 整页截图与防跳转误点 `expect_url` 前置断言；<br>3) 缺少面向 Electron `WebContentsView` 的共享浏览器桥接驱动与「改代码 → 启服务 → 自验 DOM/Console/Network/视觉 → 发现问题自动修」结构化验收证据闭环。 |
| **页面元素批注回流** | `web/src/components/work-split-pane.tsx` 已支持 2/3 栏分屏（含 `computer` / `preview` Tab）；`web/src/components/work-computer-use-panel.tsx` 已实现懒加载审计时间线与审批横幅。 | 完全空白：用户在浏览器预览中发现 UI/交互缺陷时无法直接点选元素或框选留批注，也无法自动打包 CSS/AX 选择器、局部截图、URL、视口坐标并一键注入当前 Worktree 的活跃 Worker 会话。 |
| **Mode C 桌面操控** | `looper/agents/browser/desktop/` 已落地完整骨架：`native/macos_ax_helper.swift`（933 行：`health`、`list_windows`、`hit_test`、`observe`、`reread_element`、`screenshot` 含密码框打码与浏览器排除、`act`、`release_inputs`、`idle_seconds`）、`macos_driver.py`、`service.py`、`policy.py`（含 `is_blocked_key_combo` 危险快捷键拦截）、`contract.py`、`lease.py`、`transport.py`、`cli_commands.py`（`serve`/`status`/`stop`/`print-launchd-plist`）、`desktop/src/core/desktop-service-manager.ts` 及 `desktop-approval-banner.tsx`。 | 1) **签名与安装运维缺口**：`compile_macos_helper` 每次源码哈希变化都重编译未签名二进制到 `~/.looper/desktop-service/bin/looper-desktop-helper`，导致 macOS TCC（Accessibility / Screen Recording）权限失效；`cli_commands.py` 仅有 `print-launchd-plist`，缺少 `looper desktop doctor` / `install-agent` / `restart`；<br>2) **后台投递缺口**：`macos_ax_helper.swift` 的 `safeNavigationKeys`（`Tab`/`Escape`/方向键）与 `type` 回退目前仍返回 `requires_foreground: true` 或投递到全局 `.cghidEventTap`，未接入进程/窗口级 `CGEvent.postToPid(pid)`；<br>3) **高级原语缺口**：缺少聚合态后台快照 `get_app_state` 与阻塞式条件等待 `wait`（等文案/控件/窗口出现，避免模型高频空轮询）；<br>4) **优先级契约未代码化**：未在工具说明与调度路由层固化「CLI/API → 内置浏览器 → Mode C 原生兜底」的优先级契约。 |

### 1.2 核心设计原则

1. **人机同屏、感知先于像素**：Worktree 内置共享浏览器是一等公民，人与 Agent 共用同一个隔离分区的页面视图；AI 默认以 `@eN` Accessibility Snapshot + 结构化 Console/Network 感知页面，仅在视觉验收或局部批注时采图，将页面交互 Token 消耗降低一个数量级。
2. **安全边界代码级强制**：
   - 所有页面文本、AX 快照、Console 输出、Network 响应摘要与页面批注中的页面原文 **100% 经 `untrusted fence` 包装**，阻断提示注入；
   - Cookie 导入严格限制在显式非通配 `allowed_domains`，绝不触碰用户日常 Chrome 窗口，严禁跨站 Cookie 泄漏与原始值回显；
   - Mode C 保持浏览器 App 硬排除（`browser_app`）、敏感/终端/IDE 禁入名单、危险快捷键拦截（`dangerous_shortcut`）、写动作绑定哈希审批（`expected_binding_hash`）与独立于动作队列的 `SIGUSR1` 一键急停。
3. **默认关闭基线守卫（Default-Off Guard）**：所有改变默认工具列表、Prompt、全局启动请求或运行行为的 M2 能力全部由 `system_settings` 开关门控且默认 `false`，确保存量冻结快照（`test_session_prompt_snapshots.py`、`test_gate_pagination_browser.py` 等）零回归。
4. **零新增未注册 LLM 调用（遵循 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)）**：M2 四个轨道全部为确定性协议、桥接与本地驱动层，不新增模型调用点。
5. **严格四轨零文件重叠并行**：Migration 按 `2870`（Track B）与 `2880`（Track C）独立拆表且无跨迁移硬外键耦合；Electron `desktop/`、Python `looper/agents/browser/`、批注子域与 `looper/agents/browser/desktop/` 各自独占文件边界。

---

## 2. 总体架构与四轨协作关系

```mermaid
flowchart TB
    subgraph Surfaces["人机入口与客户端"]
        ED["Track A: Electron Desktop\nEmbeddedBrowserManager (WebContentsView)\n隔离 session.fromPartition + Chrome 按域 Cookie 导入"]
        WEB["Track A/C: Web 工作台分屏\nEmbeddedBrowserPane (桌面宿主/Web 截图流降级)\n+ PageAnnotationOverlay (点选/框选批注)"]
        CLI["Track B/D: 统一 CLI\nlooper browser *  |  looper desktop doctor"]
    end

    subgraph ControlPlane["Looper Server 控制面 (/api/v1/browser/*)"]
        EB["Track B: EmbeddedBrowserBridge & Telemetry\n@eN AX Snapshot + Console + Network + Intercept\n+ expect_url 守卫 + untrusted fence + 自验闭环\n(Migration 2870)"]
        ANN["Track C: Page Annotations Service\nbrowser_tab_annotations 持久化\n+ 一键注入活跃 Worktree Worker 会话\n(Migration 2880)"]
        GATE["既有安全策略 & 审批网关\n域名白名单 / 写动作确认 / 审计落盘"]
    end

    subgraph NativeDesktop["Track D: Mode C 真后台桌面服务 (com.looper.desktop)"]
        LA["Aqua LaunchAgent (稳定签名身份)\nlooper desktop doctor / install-agent / restart"]
        AX["Swift AX Helper (looper-desktop-helper)\nget_app_state + CGEvent.postToPid 窗口级投递\n+ wait 原语 + 浏览器/密码框排除 + SIGUSR1 急停"]
    end

    subgraph Agents["Worker / Manager 执行闭环"]
        WK["Worktree Live Worker / Manager\n优先级契约: CLI/API -> 内置浏览器 -> Mode C 兜底"]
    end

    ED <-->|"本地认证桥接 / IPC"| EB
    WEB <-->|"REST + SSE 帧/事件流"| EB
    WEB <-->|"批注 CRUD + 注入"| ANN
    CLI --> EB
    CLI --> LA
    WK -->|"looper browser / MCP"| EB
    WK -->|"Mode C 兜底 (无 API 原生 App)"| LA
    ANN -->|"send_to_worker / 会话注入"| WK
    EB --> GATE
    LA --> AX
```

---

## 3. Track A：Desktop/Web 内置共享浏览器 Tab（Worktree 一等公民）

### 3.1 Electron `WebContentsView` 多标签与分屏架构（`desktop/`）

在 `desktop/src/core/embedded-browser-manager.ts` 新增独立的 `EmbeddedBrowserManager`，由 `desktop/src/main/main.ts` 持有并按需创建，不干扰现有 `chromeView` 与 `workspaceView` 生命周期：

1. **会话分区与多 Profile 隔离**：
   - 每个 Browser Profile 对应唯一持久分区：`session.fromPartition("persist:looper-browser-" + sanitizeProfileId(profileId))`；
   - 默认内置 `default` Profile，支持操作者创建命名 Profile（如 `staging`、`docs`、`local-dev`），不同 Profile 的 Cookie、LocalStorage、IndexedDB 与缓存物理隔离，且与 Looper 主工作台分区 `persist:looper-<serverId>` 完全隔离；
   - 每个 Worktree / Session 可绑定 1 个或多个内置浏览器 Tab（`tab_id = "ebt_" + 12位小写hex`），默认绑定 `default` Profile 并可在地址栏下拉切换。
2. **分屏嵌入与人机同屏接管**：
   - 在 Web 工作台分屏（`web/src/components/work-split-pane.tsx` 新增 `WorkSplitInspectorTab = "browser"`）中，前端渲染地址栏/Profile 切换器/接管指示栏与一个空的宿主占位容器（`data-embedded-browser-slot`）；
   - 当运行在 Electron `Looper.app`（`window.looperDesktop?.embeddedBrowser` 存在）时，占位容器通过 `ResizeObserver` 将视口相对矩形 `{ x, y, width, height, visible }` 通过 IPC `looper-desktop:browser-sync-bounds` 同步给主进程，`EmbeddedBrowserManager` 将对应 `WebContentsView` 叠加到主窗口 `contentView` 的精确像素区域（自动叠加 `CHROME_HEIGHT` 偏移并在 Tab 切换/抽屉遮挡/窗口失焦时隐藏或重排 z-order）；
   - **人机同屏无缝接管**：
     - 页面原生接受用户的鼠标点击、滚轮、键盘输入与登录操作；
     - 检测到用户直接在 `WebContentsView` 上产生指针/键盘事件时，`EmbeddedBrowserManager` 立即置位 `human_control_active = true` 并通知控制面暂停当前 Tab 的自动写动作（读快照不阻塞），直到用户点击「交还给 Agent」或手动操作空闲超过 3 秒后显式恢复。
3. **安全加固（`WebContentsView` 沙箱边界）**：
   - `webPreferences`: `{ contextIsolation: true, nodeIntegration: false, sandbox: true, webSecurity: true, allowRunningInsecureContent: false }`，绝不挂载 `preload-workspace.ts`（网页脚本绝对无法接触 `window.looperDesktop`）；
   - `setWindowOpenHandler` 拦截所有 `target="_blank"` 与 `window.open`，仅在目标 URL 通过域名白名单与协议校验（`https:` 或白名单 `http://localhost` / `http://127.0.0.1`）时在当前 Worktree 新建受控子 Tab，严禁打开 `file:` / `javascript:` / `chrome:` / 任意外部协议；
   - 禁用无关权限（摄像头/麦克风/地理位置/通知默认拒绝），仅在当前 Profile 允许时放行剪贴板读写。

### 3.2 按域名从系统 Chrome 一键导入/刷新 Cookie（绝不触碰日常 Chrome 窗口）

复合并增强既有 `looper/agents/browser_cookie_import.py` 安全边界，新增按域名受控导入通道：

1. **零侵入读取机制（macOS）**：
   - 新增独立模块 `looper/agents/browser_chrome_cookie_reader.py`（仅操作者显式触发且仅限本地服务调用）；
   - 读取 Chrome 用户目录下的 `Cookies` SQLite 数据库前，先使用原子文件复制（`shutil.copy2` 至 `0o700` 临时目录，同时复制 `-wal`/`-shm` 若存在）再以只读模式打开副本，**绝不启动、附加、调试或触碰用户正在运行的 Chrome 窗口或进程**；
   - 在 macOS 上经系统 Keychain（`Chrome Safe Storage`）执行 PBKDF2-HMAC-SHA1 + AES-128-CBC 解密（仅对命中 `allowed_domains` 的行在内存中解密，未命中域名的行在 SQL `WHERE host_key IN (...)` 阶段即被过滤，内存中不接触其他站点密文）；
   - 解密结果直接喂入现有 `browser_cookie_import.validate_and_save(...)` 管道，复用其非通配域名校验、单次上限（`MAX_COOKIES_PER_IMPORT = 500`）与 `0o600` 落盘约束，接口响应**严禁返回任何原始 Cookie 值**，仅返回 `{ profile_id, domain, imported_count, cookie_names, refreshed_at }`。
2. **注入隔离 Electron Partition**：
   - Electron `EmbeddedBrowserManager` 收到导入/刷新完成事件后，通过本地认证接口拉取该 Profile 对应的受控 Cookie 集合（或直接由主进程本地读取 `0o600` 文件），逐条校验 `cookie.domain` 精确匹配 `allowed_domains` 后调用 `partSession.cookies.set(...)` 写入目标 `persist:looper-browser-<profileId>` 分区，绝不写入其他分区；
   - 支持「一键刷新（Refresh）」与「一键清空某域名 Cookie（Clear Domain）」操作，全部记录审计日志（脱敏，不含 Cookie 值）。

### 3.3 Web 端降级展示（共享视图 / 截图流与控制栏）

当用户通过普通浏览器或远程客户端访问 Looper Web 工作台（`window.looperDesktop?.embeddedBrowser` 不存在）时，`web/src/components/embedded-browser-pane.tsx` 自动切换为 **Remote / Web 降级模式**：
- 顶部保留统一的控制栏：后退/前进/刷新、地址栏（按白名单校验跳转）、Profile 选择器、按域名导入 Cookie 弹窗、手动截图按钮、`Console / Network` 折叠抽屉、以及 Track C 的「标注元素」开关；
- 主视口展示来自后端 SSE/轮询的最新视口帧流（复用受控 PNG/WebP 帧端点 `/api/v1/browser/embedded_frame`，默认 1 FPS 按需节流、仅在 Tab 激活时拉取，零后台空闲带宽消耗）；
- 支持在降级画布上点击转发受控交互（受既有写策略门控）以及完整使用 Track C 的页面元素批注回流。

### 3.4 Electron Preload IPC 契约（`desktop/src/preload/preload-workspace.ts`）

仅在 `active.kind === "local"`（本机服务）且 `browser.embedded.enabled = true` 时启用：

```ts
export interface EmbeddedBrowserBridge {
  listTabs(worktreeKey?: string): Promise<EmbeddedBrowserTabSummary[]>;
  openTab(req: {
    worktreeKey: string;
    sessionKey?: string;
    profileId?: string;
    url: string;
  }): Promise<{ ok: boolean; tab?: EmbeddedBrowserTabSummary; error?: string }>;
  closeTab(tabId: string): Promise<{ ok: boolean; error?: string }>;
  navigate(tabId: string, url: string): Promise<{ ok: boolean; url?: string; error?: string }>;
  syncBounds(req: {
    tabId: string;
    bounds: { x: number; y: number; width: number; height: number };
    visible: boolean;
  }): Promise<{ ok: boolean }>;
  setHumanControl(tabId: string, active: boolean): Promise<{ ok: boolean }>;
  importChromeCookies(req: {
    profileId: string;
    allowedDomains: string[];
    chromeProfile?: string;
  }): Promise<{ ok: boolean; domains?: Array<{ domain: string; count: number; cookieNames: string[] }>; error?: string }>;
  onTabEvent(cb: (ev: EmbeddedBrowserTabEvent) => void): () => void;
}
```

---

## 4. Track B：AI-Native 页面感知与全栈自验协议（`looper browser` 统一工具面，Migration `2870`）

### 4.1 统一控制面：双后端路由与 `looper browser` CLI

为让 Agent、运维脚本与开发者拥有一致的页面操控体验，新增统一控制面：
- **双后端透明路由（`EmbeddedBrowserRouter`）**：
  - 当目标 `tab_id` 归属活跃 Electron `WebContentsView`（桌面宿主在线）时，通过本地受认证回环控制通道（`127.0.0.1` 随机端口 + 一次性会话 Bearer Token，绝不监听 `0.0.0.0`）转发给 `EmbeddedBrowserManager`（借助 Electron `webContents.debugger` 仅放行白名单只读/受控 CDP 命令，沿用 D9 安全边界）；
  - 当无桌面宿主（无头服务器、CI、远程访问或后台无人值守 Worker）时，自动路由到既有 Mode A `PlaywrightDriver`，对外暴露 100% 相同的工具语义、返回结构与安全围栏。
- **统一 `looper browser` CLI（`looper/agents/browser/cli_commands.py` + `looper/cli.py`）**：
  - 所有子命令支持 `--json` 机器可读输出，默认经本地 Looper Server `/api/v1/browser/*` 执行，受同一套权限与策略门控：
    - `looper browser open <url> [--worktree <key>] [--profile <id>]`
    - `looper browser tabs [--worktree <key>]`
    - `looper browser snapshot <tab> [--delta] [--max-chars <n>]`
    - `looper browser click <tab> <@eN> [--expect-url <glob_or_prefix>] [--purpose <text>]`
    - `looper browser fill <tab> --field @eN=val [--submit @eM] [--expect-url <url>]`
    - `looper browser screenshot <tab> [--full-page] [--ref @eN] [--out <path>]`
    - `looper browser console <tab> [--level error|warn|all] [--since <seq>]`
    - `looper browser network <tab> [--status-gte 400] [--url-contains <sub_str>] [--since <seq>]`
    - `looper browser intercept add|list|remove <tab> ...`
    - `looper browser verify <tab> --url <url> [--expect-no-console-errors] [--expect-no-5xx] [--full-page]`
    - `looper browser cookies import-chrome --profile <id> --domain <host> [--domain <host2>]`

### 4.2 AI-Native 页面感知原语增强

1. **Accessibility Snapshot（`@eN` 语义 ref）优先**：
   - 沿用并升级 `looper/agents/browser/snapshot.py`：在保持 `e1` / `e2` 兼容的同时，统一支持 `@e1` / `@e2` 语义前缀归一化（输入 `@e1` 与 `e1` 均合法，`REF_PATTERN = r"^@?e[1-9][0-9]*$"`）；
   - 默认模式先输出紧凑 AX 树（含 role、accessible name、状态位 `disabled/checked/expanded/focused`、当前 URL 与 `delta` 增量模式），相比整页视觉截图平均节省 **85%–95% Token**；
   - 密码输入控件（`type="password"` / `autocomplete="current-password"` / `role="password"`）值永远强制脱敏为 `[redacted]`。
2. **原生 `console` 与 `network` 遥测采集**：
   - 在 `PlaywrightDriver`（监听 `page.on("console")`, `page.on("pageerror")`, `page.on("request")`, `page.on("response")`, `page.on("requestfailed")`）与 Electron `WebContentsView`（`console-message` 事件 + `webRequest` / 受控 Debugger `Network.*`）同步采集：
     - **Console**：`seq`、`level`（`log`/`info`/`warn`/`error`/`pageerror`）、`text`（上限 4 KiB 截断并脱敏 Bearer/Cookie 头）、`source_url`、`line_number`、`created_at`；
     - **Network**：`seq`、`method`、`url`（剥离敏感 query 参数如 `token`/`key`/`sig`）、`resource_type`、`status_code`、`duration_ms`、`error_text`、`request_headers_redacted`、`response_content_type`、`body_preview_redacted`（仅对 `status >= 400` 且文本类响应截取前 1 KiB 并脱敏，绝不采集 `Set-Cookie` / `Authorization`）；
   - 单 Tab 内存环形缓冲上限：Console 500 条、Network 500 条，同时异步批量写入 Migration `2870` 表供验收证据回溯。
3. **受控请求拦截（`intercept`）**：
   - 允许在指定 `tab_id`（仅限白名单域名，禁止拦截身份认证/SSO 主机）注册临时拦截规则，支持 3 种动作：
     - `mock`：返回指定 HTTP `status`、`content_type` 与 JSON/文本 `body`（用于复现边缘态/报错态）；
     - `block`：中止匹配请求（用于验证弱网/依赖降级）；
     - `delay`：注入有界延迟（`0 < delay_ms <= 10000`）验证前端 Loading 与防抖。
   - 规则绑定 `tab_id` 生命周期，Tab 关闭或会话结束自动清空，绝不污染其他 Tab 或宿主机网络。
4. **防跳转误点守卫（`expect_url`）与整页截图（`full_page`）**：
   - `browser_click`、`browser_fill`、`browser_select`、`browser_press` 新增可选参数 `expect_url: str | None`（支持精确 URL、前缀或单段通配）；
   - 执行写动作前由代码核对 `driver.current_url(tab_id)`：若页面在快照后发生异步跳转/重定向导致不匹配 `expect_url`，**立即拦截执行**并返回确定性错误 `code = "url_mismatch"`（附带 `expected_url` 与 `actual_url`），避免误点新页面按钮；
   - `browser_screenshot` 新增可选参数 `full_page: bool = False`（最大高度受 `MAX_FULL_PAGE_HEIGHT_PX = 16000` 保护，密码框区域同样打码）。
5. **100% `untrusted fence` 防提示注入**：
   - 统一通过 `looper/agents/browser/snapshot.py` 的 `fence_web_content(...)`（或 `looper/agents/untrusted.py`）包装以下**所有**返回给模型的页面衍生文本：
     - `browser_snapshot`（全量与增量）
     - `browser_extract_text`
     - `browser_console_list` 的每条日志文本
     - `browser_network_list` 的错误文本与 `body_preview_redacted`
     - Track C 注入给 Worker 的页面文本摘录（DOM 文本、页面标题、AX name）
   - 任何包含伪造围栏结束标记的内容先经转义，再套用带 `url`、`tab_id` 与时间戳的不可信围栏。

### 4.3 全栈自验闭环与验收证据落盘

定义标准自验闭环协议 `browser.verify_run`（对应工具 `browser_verify_page` 与 CLI `looper browser verify`）：

1. **闭环流程**：`Worker 修改代码` → `启动/确认本机 dev server 就绪` → `内置浏览器打开目标路由` → `自动采集：@eN AX Snapshot + Console Error 计数 + Network >=400/Failed 列表 + 整页截图` → `代码层判定 Pass / Fail` → `若 Fail，把结构化失败项（Console 堆栈 + 失败 API + 截图路径）直接返回给 Worker 自动修复并重跑，直至全绿或达到上限（默认 max_rounds = 3）`。
2. **证据落盘**：每次自验写入 `browser_verification_runs` 表，并在 `<runtime_root>/browser/evidence/<run_id>/` 下落盘 `snapshot.txt`、`console.json`、`network.json`、`fullpage.png`（权限 `0o600`），可直接作为 M1 `change_packages` 或 PR 验收的可验证证据引用。

### 4.4 Track B 新增 `/api/v1/browser/*` API 契约（`looper/agents/v1_domains/browser_embedded.py`）

全部受 `optional_capabilities.embedded_browser_v1_enabled`（`browser.enabled && browser.embedded.enabled`）门控，均为 `operator_only=True`：

| Operation ID | HTTP 路由 | Risk | ActionLevel | Read-Only Mobile | 说明 |
| --- | --- | --- | --- | --- | --- |
| `browser.embedded_tabs_list` | `POST /api/v1/browser/embedded_tabs_list` | `read` | `INSIDE` | 允许 | 列出 Worktree/Session 绑定的共享浏览器 Tab |
| `browser.embedded_tab_open` | `POST /api/v1/browser/embedded_tab_open` | `write` | `INSIDE` | 拒绝 | 打开/绑定新的共享浏览器 Tab（校验 URL 白名单与 Profile） |
| `browser.embedded_tab_close` | `POST /api/v1/browser/embedded_tab_close` | `write` | `INSIDE` | 拒绝 | 关闭共享浏览器 Tab 并回收拦截规则 |
| `browser.embedded_frame` | `POST /api/v1/browser/embedded_frame` | `read` | `INSIDE` | 允许 | 获取 Web 降级视图的最新脱敏视口帧与元数据 |
| `browser.console_list` | `POST /api/v1/browser/console_list` | `read` | `INSIDE` | 允许 | 查询 Tab 采集的 Console 日志（返回经 fence 标记的脱敏视图） |
| `browser.network_list` | `POST /api/v1/browser/network_list` | `read` | `INSIDE` | 允许 | 查询 Tab 采集的 Network 请求列表（脱敏敏感头/参数） |
| `browser.intercept_set` | `POST /api/v1/browser/intercept_set` | `write` | `INSIDE` | 拒绝 | 添加或更新 Tab 级受控请求拦截规则（`mock`/`block`/`delay`） |
| `browser.intercept_remove` | `POST /api/v1/browser/intercept_remove` | `write` | `INSIDE` | 拒绝 | 删除单条或清空 Tab 级拦截规则 |
| `browser.verify_run` | `POST /api/v1/browser/verify_run` | `write` | `INSIDE` | 拒绝 | 执行全栈自验（AX + Console + Network + 整页截图）并落盘证据 |
| `browser.verify_list` | `POST /api/v1/browser/verify_list` | `read` | `INSIDE` | 允许 | 查询历史自验记录与证据摘要 |
| `browser.cookie_import_chrome` | `POST /api/v1/browser/cookie_import_chrome` | `high` | `MACHINE` | 拒绝 | 按显式域名白名单从本机 Chrome 只读副本一键导入/刷新 Cookie（`credential_write=True`, `confirms=True`） |

---

## 5. Track C：页面元素批注回流（Page Annotations，Migration `2880`）

### 5.1 交互流程（人机协作零摩擦）

1. **触发标注模式**：操作者在内置共享浏览器顶部工具栏（Electron 原生宿主或 Web 降级画布均可）点击 **「标注元素（Annotate）」**（快捷键 `⌘⇧A`）。
2. **点选元素 / 框选区域**：
   - **元素点选模式（默认）**：仅在操作者激活标注态时，由宿主向当前视图临时注入只读隔离高亮层（Shadow DOM 隔离，不修改页面业务 DOM，退出标注态立即卸载）；悬停实时高亮目标元素边界，点击后自动采集：
     - `css_selector`（最短稳定选择器，优先 `data-testid` / `id` / 唯一语义路径）
     - `ax_role`、`ax_name`、`snapshot_ref`（若与最近快照匹配则附 `@eN`）
     - `url`、`page_title`
     - `viewport_rect`（`{ x, y, width, height, viewport_width, viewport_height, device_pixel_ratio }`）
     - `element_text_excerpt`（上限 300 字符，入模前必套 `untrusted fence`）
     - `crop_screenshot_path`（自动按元素外扩 24px 裁剪的局部 PNG，密码框区域仍强制打码，权限 `0o600`）
   - **区域框选模式（拖拽矩形）**：用于标注空白排版、对齐问题或 Canvas/图片区域，采集 `selection_mode = 'region'`、`viewport_rect` 与局部裁剪图。
3. **填写批注并持久化**：
   - 弹出紧凑批注气泡，操作者输入修改意见（如「这个按钮在窄屏下换行了，对齐到右侧操作区」），可选择严重度（`bug` / `ux` / `copy` / `question`）；
   - 提交后写入 `browser_tab_annotations`（状态 `open`），页面上保留编号锚点徽章（`#1`, `#2`）。
4. **一键注入当前 Worktree 活跃 Worker 会话**：
   - 操作者可单条点击 **「发送给 Worker」**，或在批注抽屉中点击 **「批量注入全部未处理批注（N）」**；
   - 服务端 `looper/agents/browser/annotations.py` 将选中批注组装为结构化任务消息（用户意见为可信指令，页面 URL/选择器/文本摘录经 `untrusted fence` 隔离，附带裁剪截图附件路径供支持视觉的 Profile 读取），通过 `LiveWorkerPool.send_to_worker(...)`（若无活跃 Worker 则写入绑定 `session_key` 的对话队列）注入；
   - 注入成功后**原子事务更新**对应批注行的 `status = 'consumed'`、`consumed_at = now()`、`consumed_by_session_key` 与 `consumed_by_dispatch_id`，防止重复消费；支持人工将误标项置为 `dismissed`。

### 5.2 Track C API 契约（`looper/agents/v1_domains/browser_annotations.py`）

受 `browser.enabled && browser.annotations.enabled` 门控，`operator_only=True`：

| Operation ID | HTTP 路由 | Risk | ActionLevel | Read-Only Mobile | 说明 |
| --- | --- | --- | --- | --- | --- |
| `browser.annotation_create` | `POST /api/v1/browser/annotation_create` | `write` | `INSIDE` | 拒绝 | 创建页面元素/框选批注并保存脱敏局部截图 |
| `browser.annotation_list` | `POST /api/v1/browser/annotation_list` | `read` | `INSIDE` | 允许 | 按 `tab_id` / `worktree_key` / `status` 查询批注列表 |
| `browser.annotation_update` | `POST /api/v1/browser/annotation_update` | `write` | `INSIDE` | 拒绝 | 编辑批注意见或标记为 `dismissed` |
| `browser.annotation_inject` | `POST /api/v1/browser/annotation_inject` | `write` | `INSIDE` | 拒绝 | 将一条或多条 `open` 批注一键注入当前 Worktree 活跃 Worker 会话并标记 `consumed` |

---

## 6. Track D：真后台不抢焦点 Mode C Computer Use 实盘打通

### 6.1 现有实现完成度与缺口精确盘点

基于对 `looper/agents/browser/desktop/` 的逐文件核查，当前基线已完成约 **70%** 基础设施，剩余 **30%** 为决定日常可实盘使用的最后一公里：

- **已完备（直接复用，不推倒重来）**：
  - 本地认证 Unix Socket RPC 协议（`contract.py` + `transport.py`：内核 `SO_PEERCRED`/UID 校验、nonce 防重放、短期 capability 令牌、4 MiB 帧上限）；
  - 机器级独占租约（`lease.py`）、浏览器/敏感/IDE 禁入名单与危险快捷键黑名单（`policy.py`）、`SIGUSR1` 独立急停通道（`cli_commands.py` + `service.py`）；
  - 写动作观察绑定哈希（`expected_binding_hash`）与 Web 内联审批横幅（`desktop-approval-banner.tsx`）。
- **必须补齐的 4 大实盘缺口**：
  1. **稳定签名 Aqua LaunchAgent 运维闭环缺失**：每次 `swiftc` 重编译都破坏 macOS TCC 权限信任，且缺少一键安装、体检与重启命令；
  2. **真后台窗口级输入投递不完整**：非按钮控件的键盘导航与文本输入仍回退到全局 `.cghidEventTap` 或被迫 `requires_foreground`；
  3. **缺少 `get_app_state` 聚合快照与 `wait` 条件等待原语**：模型不得不反复调用 `list_windows` + `observe` 轮询等待弹窗或加载完成，耗时且烧 Token；
  4. **工具优先级契约未在代码与提示词守卫中固化**：需硬性约束 Agent 优先使用 CLI/API 与内置共享浏览器，仅在无 API 的原生桌面 App 场景下才启用 Mode C。

### 6.2 稳定签名 `com.looper.desktop` Aqua LaunchAgent 与 `looper desktop doctor`

1. **稳定签名身份（解决 TCC 反复失权）**：
   - 将 Swift Helper 打包为固定路径与固定 Bundle Identifier 的原生 `.app` 束：`~/Library/Application Support/Looper/LooperDesktopHelper.app`（`CFBundleIdentifier = com.looper.desktop`）；
   - 在 `compile_macos_helper` 后自动执行签名步骤：优先使用环境变量/配置指定的开发者签名证书（`LOOPER_DESKTOP_SIGN_IDENTITY`），本机无开发者证书时使用固定 designated requirement 的自签证书或稳定 ad-hoc 标识（并把签名指纹与 SHA-256 写入 `doctor` 体检输出），避免每次运行路径漂移触发 macOS 撤销 Accessibility / Screen Recording 授权；
   - `desktop/scripts/release-macos.sh` 发版打包时随 `Looper.app` 一并签名公证内嵌的 `LooperDesktopHelper.app`。
2. **`looper desktop` 运维子命令（兼容保留 `looper desktop-service`）**：
   - 新增 `looper desktop doctor [--json]`：一站式无侵入体检，输出 7 项结构化诊断与一键修复指引：
     1. LaunchAgent plist 是否已安装至 `~/Library/LaunchAgents/com.looper.desktop.plist` 且 `LimitLoadToSessionType == "Aqua"`；
     2. `launchctl print gui/<uid>/com.looper.desktop` 运行态与 PID；
     3. Unix Socket 可达性与响应延迟（ms）；
     4. Helper 二进制路径、代码签名状态与 `CFBundleIdentifier` 一致性；
     5. `AXIsProcessTrusted()`（辅助功能）权限灯；
     6. `CGPreflightScreenCaptureAccess()`（录屏）权限灯；
     7. 当前机器独占租约状态（空闲 / 被某会话占用）。
   - 新增 `looper desktop install-agent` / `uninstall-agent` / `restart`：自动渲染 Aqua plist、创建日志目录、经 `launchctl bootstrap gui/<uid>` / `bootout` / `kickstart -k` 完成无痛启停，并同步暴露给 `Looper.app` 的 `DesktopServiceManager`。

### 6.3 后台 AX `get_app_state`、窗口级事件投递与 `wait` 原语

1. **后台 AX 状态快照（`desktop_get_app_state`）**：
   - 协议扩展：`contract.py` `KINDS` 保持向后兼容（`PROTOCOL_VERSION` 维持 `1`，或在 `observe` 中通过 `mode="app_state"` 扩展，不破坏旧测试）；
   - Swift Helper 新增 `get_app_state` 操作：给定已批准的 `bundle_id`（严禁浏览器/禁入名单 App），**不激活前台**，直接经 `AXUIElementCreateApplication(pid)` 遍历可见窗口列表、当前焦点控件、菜单/工具栏摘要与顶层交互元素树（默认深度 `<= 6`、元素上限 `200`、`AXSecureTextField` 强制 `[redacted]` + `value_hash`），返回带 `observation_id` 的紧凑结构化状态，并支持与上次快照的增量 diff。
2. **真后台窗口级事件投递（不拉前台、不抢主人鼠标键盘）**：
   - **一级路径（纯 AX 语义动作，首选）**：
     - `click` → `AXUIElementPerformAction(el, kAXPressAction)`（或复选框/展开项的 `kAXConfirmAction` / `kAXPickAction`）；
     - `type` → `AXUIElementSetAttributeValue(el, kAXValueAttribute, text)`（支持先写入再 `reread_element` 校验生效）；
     - `select` → `AXUIElementSetAttributeValue(el, kAXSelectedAttribute / kAXValueAttribute)`。
   - **二级路径（进程级事件投递，零抢焦点）**：
     - 当目标 App 对导航键（`Tab`、`Escape`、方向键、`PageUp/Down`）或 `type`（如自定义非原生文本框）不响应 AX 属性写入时，Swift Helper **绝不调用 `NSRunningApplication.activate`，也绝不移动系统光标**，而是构造 `CGEvent(keyboardEventSource: nil, virtualKey: ..., keyDown: true/false)` 并调用 **`event.postToPid(pid)`** 直接投递至目标进程；
     - 投递后立即执行 `reread_element` / AX 状态比对验证效果；若目标 App（如部分沙盒化 Electron/游戏应用）忽略 `postToPid`，才返回 `requires_foreground: true`。
   - **三级路径（显式前台回退，严格受控）**：
     - 仅在操作者针对本次动作（携带 `expected_binding_hash`）明确批准前台回退后执行一次，且执行前必做 `verifyForegroundHit` / `verifyForegroundKeyboardTarget` 实时 z-order 校验；检测到用户鼠标/键盘活动立即触发接管暂停。
3. **条件等待原语（`desktop_wait`）**：
   - 工具参数：`{ bundle_id, window_id?, condition: "text_appears" | "element_appears" | "element_gone" | "window_appears", query: { text?, role?, name? }, timeout_ms: 1000..30000, poll_interval_ms?: 250..2000 }`；
   - 由 `DesktopService` 侧在单次 RPC 内按有界轮询（`asyncio.timeout` / 单调时钟截止）反复调用只读 AX 查询，满足条件立即返回最新 `observation_id` 与命中元素 `ref`，超时返回确定性 `code = "wait_timeout"`，彻底消除模型多轮空等，并随时响应 `SIGUSR1` 急停中断。

### 6.4 工具优先级契约与安全门控

1. **三层工具优先级契约（代码与调度守卫固化）**：
   - **L1（最高优先）**：CLI / REST API / MCP 结构化工具（确定性最高、零视觉开销）；
   - **L2（Web 与内部平台优先）**：Worktree 内置共享浏览器（Track A/B，`@eN` AX Snapshot + Console/Network + 隔离 Cookie）；
   - **L3（仅无 API 原生桌面 App 兜底）**：Mode C 真后台 Computer Use（浏览器 App 一律硬拒绝返回 `browser_app`；终端/IDE/系统设置/密码管理器一律硬拒绝返回 `forbidden`）。
   - 该契约写入 `looper/agents/browser/desktop/tools.py` 的工具描述与策略说明中（仅在开关开启时注入，关闭时零变更），且由 `policy.py` 在代码层拦截所有浏览器 bundle ID 的桌面操作尝试。
2. **高风险写动作审批与一键急停**：
   - 所有 Mode C 写动作继续强制校验 `expected_binding_hash`（绑定 `observation_id` + `bundle_id` + `ref` + `arguments`），危险快捷键经 `is_blocked_key_combo` fail-closed 拦截；
   - 保留 `SIGUSR1` + 租约吊销 + `release_inputs()` 一键急停链路，确保任何卡死或误操作可在 `< 200ms` 内中止。

---

## 7. 4 条并行实现轨道精确文件边界表与依赖关系

### 7.1 并行轨道文件所有权矩阵（零重叠）

| 轨道 | 建议分支 | 独占新增/修改文件（零重叠） | 禁止触碰范围 |
| --- | --- | --- | --- |
| **Track A**（Desktop/Web 内置共享浏览器 Tab + Chrome 按域 Cookie 导入） | `codex/m2-track-a-embedded-browser-ui` | `desktop/src/core/embedded-browser-manager.ts`<br>`desktop/src/core/embedded-browser-manager.test.ts`<br>`desktop/src/main/main.ts`（仅挂载 `EmbeddedBrowserManager` IPC）<br>`desktop/src/preload/preload-workspace.ts`（仅新增 `embeddedBrowser` 桥接）<br>`looper/agents/browser_chrome_cookie_reader.py`<br>`tests/test_browser_chrome_cookie_reader.py`<br>`web/src/components/embedded-browser-pane.tsx`<br>`web/src/components/embedded-browser-pane.test.tsx`<br>`web/src/components/work-split-pane.tsx`（新增 `"browser"` Inspector Tab）<br>`changes/m2-track-a-embedded-browser-ui.md` | Track B/C 迁移与核心后端、`looper/agents/browser/desktop/`、`mobile/ios/` |
| **Track B**（`looper browser` 统一工具面 + AI-Native 感知 + 全栈自验，Migration `2870`） | `codex/m2-track-b-browser-protocol` | `looper/db/migrations/embedded_browser_control.py`（Migration `2870`）<br>`looper/db/embedded_browser.py`<br>`looper/agents/browser/embedded_driver.py`<br>`looper/agents/browser/telemetry.py`<br>`looper/agents/browser/verifier.py`<br>`looper/agents/browser/cli_commands.py`<br>`looper/agents/browser/driver.py`（扩展 `console`/`network`/`intercept`/`full_page` 接口）<br>`looper/agents/browser/playwright_driver.py`（实现遥测与拦截）<br>`looper/agents/browser/snapshot.py`（`@eN` 归一化与遥测围栏 helper）<br>`looper/agents/browser/sessions.py`（`expect_url` 守卫与自验闭环）<br>`looper/agents/browser/tools.py`（新增 `browser_console`/`browser_network`/`browser_intercept`/`browser_verify_page`）<br>`looper/agents/v1_domains/browser_embedded.py`<br>`tests/test_embedded_browser_db.py`<br>`tests/test_browser_telemetry_and_intercept.py`<br>`tests/test_browser_expect_url_and_fence.py`<br>`changes/m2-track-b-browser-protocol.md` | Track A `desktop/`/`web/`、Track C 迁移与批注模块、Track D `looper/agents/browser/desktop/` |
| **Track C**（页面元素批注回流，Migration `2880`） | `codex/m2-track-c-page-annotations` | `looper/db/migrations/browser_tab_annotations.py`（Migration `2880`）<br>`looper/db/browser_annotations.py`<br>`looper/agents/browser/annotations.py`<br>`looper/agents/v1_domains/browser_annotations.py`<br>`web/src/components/page-annotation-overlay.tsx`<br>`web/src/components/page-annotation-drawer.tsx`<br>`web/src/components/page-annotation-overlay.test.tsx`<br>`web/src/lib/api-browser-annotations.ts`<br>`tests/test_browser_annotations_db.py`<br>`changes/m2-track-c-page-annotations.md` | Track A Electron 主进程、Track B 迁移与驱动、Track D `looper/agents/browser/desktop/` |
| **Track D**（真后台不抢焦点 Mode C Computer Use 实盘打通） | `codex/m2-track-d-background-computer-use` | `looper/agents/browser/desktop/native/macos_ax_helper.swift`（`get_app_state` + `postToPid` + 签名 bundle 适配）<br>`looper/agents/browser/desktop/macos_driver.py`（签名封装、`get_app_state`、`wait` 支持）<br>`looper/agents/browser/desktop/doctor.py`（`doctor` / `install-agent` / `uninstall-agent` / `restart`）<br>`looper/agents/browser/desktop/cli_commands.py`（挂载 `doctor`/`install-agent`/`restart`）<br>`looper/agents/browser/desktop/service.py`（`get_app_state` / `wait` 处理）<br>`looper/agents/browser/desktop/tools.py`（`desktop_get_app_state` / `desktop_wait` + 工具优先级契约）<br>`desktop/src/core/desktop-service-manager.ts`（接入 `doctor` 与 LaunchAgent 启停）<br>`desktop/src/core/desktop-service-manager.test.ts`<br>`tests/test_desktop_doctor.py`<br>`tests/test_desktop_background_delivery.py`<br>`changes/m2-track-d-background-computer-use.md` | Track A `embedded-browser-manager.ts`、Track B/C 迁移与浏览器遥测/批注模块 |

### 7.2 依赖关系与共享登记点策略

```mermaid
flowchart LR
    B["Track B (Migration 2870)\n控制面协议与遥测"] --> A["Track A (Electron/Web 共享 Tab)\n消费 /api/v1/browser/embedded_*"]
    B --> C["Track C (Migration 2880)\n批注落盘与 Worker 注入"]
    A -. "联调集成" .-> C
    D["Track D (Mode C 后台桌面)\n完全独立可并行开发合入"]
```

- **并行策略**：Track B 与 Track D **零依赖**，可第一批同时开工；Track A 与 Track C 按本文冻结的 `/api/v1/browser/*` Schema 与 `tab_id` 约定同步开发（单测使用 mock/stub，集成联调在 Track B 合入后一键跑通）。
- **4 个轻量共享登记点**（按字母序追加，避免冲突）：
  1. `looper/agents/browser/browser_settings.py`：新增 3 个默认关闭布尔开关（`browser.embedded.enabled`、`browser.annotations.enabled`、`browser.desktop.background_v2.enabled`）；
  2. `looper/cli.py`：Track B 挂载 `browser` 子命令组，Track D 挂载 `desktop` 别名/子命令（含 `doctor`/`install-agent`/`restart`）；
  3. `tests/operation_levels.json`：登记 Track B/C 新增的 `/api/v1/browser/*` `operationId → ActionLevel`；
  4. `looper/agents/mobile_auth.py`：在 `_READ_ONLY_DENIED_OPS` 追加 Track B/C 新增的全部写操作 `operationId`。
- **原生客户端适配（遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)）**：
  - macOS Desktop 的内置共享浏览器与 `doctor` 适配已分别纳入 Track A 与 Track D；
  - iOS（`mobile/ios/`）：iOS 端不承载 Electron `WebContentsView` 或 macOS Mode C，但在 Track B/C 服务端合入后，按 RFC 0003 评估是否需要为 iOS 只读展示自验证据摘要与待处理批注列表（默认静默忽略未知 SSE 事件与新端点，保持向后兼容）。

---

## 8. Migration `2870`（与 Track C `2880`）完整 DDL 及 `test_bridge_schema_db.py` 兼容方案

### 8.1 Migration `2870`：`embedded_browser_control`（Track B 独占）

新建文件：`looper/db/migrations/embedded_browser_control.py`
- `name = "embedded_browser_control"`
- `order = pending_order = 2870`
- 严格遵循 `looper/db/migrations/__init__.py` 自动发现规范，定义 `fresh_ddl`、`rollback_ddl`、`async def pending(conn) -> bool` 与 `async def apply(conn, *, sql, state) -> bool`。

```sql
CREATE TABLE IF NOT EXISTS embedded_browser_tabs (
    tab_id             TEXT PRIMARY KEY,                -- 'ebt_' || 12位小写hex
    worktree_key       TEXT NOT NULL CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    session_key        TEXT NULL,
    task_id            TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    profile_id         TEXT NOT NULL DEFAULT 'default'
                       CHECK (char_length(btrim(profile_id)) BETWEEN 1 AND 64),
    partition_name     TEXT NOT NULL
                       CHECK (partition_name LIKE 'persist:looper-browser-%'),
    backend_kind       TEXT NOT NULL DEFAULT 'playwright'
                       CHECK (backend_kind IN ('electron_view', 'playwright')),
    current_url        TEXT NOT NULL DEFAULT 'about:blank',
    page_title         TEXT NOT NULL DEFAULT '',
    state              TEXT NOT NULL DEFAULT 'open'
                       CHECK (state IN ('open', 'closed')),
    human_control      BOOLEAN NOT NULL DEFAULT false,
    last_snapshot_url  TEXT NULL,
    last_snapshot_at   TIMESTAMPTZ NULL,
    created_by         TEXT NOT NULL DEFAULT 'operator',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at          TIMESTAMPTZ NULL,
    CHECK ((state = 'closed') = (closed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_embedded_browser_tabs_worktree_state
    ON embedded_browser_tabs (worktree_key, state, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_embedded_browser_tabs_session
    ON embedded_browser_tabs (session_key)
    WHERE session_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS browser_console_entries (
    entry_id           TEXT PRIMARY KEY,                -- 'bce_' || 16位小写hex（避免新增未使用序列差异）
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL CHECK (seq >= 1),
    level              TEXT NOT NULL
                       CHECK (level IN ('debug', 'log', 'info', 'warn', 'error', 'pageerror')),
    message_text       TEXT NOT NULL,                   -- 已截断 <= 4096 字符且脱敏，入模前必套 untrusted fence
    source_url         TEXT NOT NULL DEFAULT '',
    line_number        INTEGER NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tab_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_browser_console_entries_tab_level
    ON browser_console_entries (tab_id, level, seq DESC);

CREATE TABLE IF NOT EXISTS browser_network_entries (
    entry_id           TEXT PRIMARY KEY,                -- 'bne_' || 16位小写hex
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    seq                INTEGER NOT NULL CHECK (seq >= 1),
    method             TEXT NOT NULL CHECK (char_length(btrim(method)) BETWEEN 1 AND 16),
    url                TEXT NOT NULL,                   -- 已剥离敏感 query 参数
    resource_type      TEXT NOT NULL DEFAULT 'fetch',
    status_code        INTEGER NULL CHECK (status_code IS NULL OR status_code BETWEEN 100 AND 599),
    duration_ms        INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    error_text         TEXT NOT NULL DEFAULT '',
    response_mime      TEXT NOT NULL DEFAULT '',
    body_preview       TEXT NOT NULL DEFAULT '',        -- 仅 status >= 400 文本响应前 1024 字符且脱敏
    intercepted_by     TEXT NULL,                       -- 命中拦截规则 rule_id（若有）
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tab_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_browser_network_entries_tab_status
    ON browser_network_entries (tab_id, status_code, seq DESC);

CREATE TABLE IF NOT EXISTS browser_intercept_rules (
    rule_id            TEXT PRIMARY KEY,                -- 'bir_' || 12位小写hex
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    url_pattern        TEXT NOT NULL CHECK (char_length(btrim(url_pattern)) BETWEEN 1 AND 512),
    method_filter      TEXT NULL CHECK (method_filter IS NULL OR char_length(btrim(method_filter)) BETWEEN 1 AND 16),
    action             TEXT NOT NULL CHECK (action IN ('mock', 'block', 'delay')),
    status_code        INTEGER NULL CHECK (status_code IS NULL OR status_code BETWEEN 100 AND 599),
    content_type       TEXT NOT NULL DEFAULT 'application/json',
    response_body      TEXT NOT NULL DEFAULT '',
    delay_ms           INTEGER NULL CHECK (delay_ms IS NULL OR delay_ms BETWEEN 1 AND 10000),
    enabled            BOOLEAN NOT NULL DEFAULT true,
    hit_count          INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT browser_intercept_rules_action_payload_check
        CHECK (
            (action = 'mock' AND status_code IS NOT NULL)
            OR (action = 'block')
            OR (action = 'delay' AND delay_ms IS NOT NULL)
        )
);

CREATE INDEX IF NOT EXISTS idx_browser_intercept_rules_tab_enabled
    ON browser_intercept_rules (tab_id, enabled);

CREATE TABLE IF NOT EXISTS browser_verification_runs (
    run_id             TEXT PRIMARY KEY,                -- 'bvr_' || 12位小写hex
    tab_id             TEXT NOT NULL REFERENCES embedded_browser_tabs(tab_id) ON DELETE CASCADE,
    worktree_key       TEXT NOT NULL,
    task_id            TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    target_url         TEXT NOT NULL,
    final_url          TEXT NOT NULL DEFAULT '',
    verdict            TEXT NOT NULL CHECK (verdict IN ('pass', 'fail', 'error')),
    console_error_cnt  INTEGER NOT NULL DEFAULT 0 CHECK (console_error_cnt >= 0),
    network_error_cnt  INTEGER NOT NULL DEFAULT 0 CHECK (network_error_cnt >= 0),
    expect_no_console  BOOLEAN NOT NULL DEFAULT true,
    expect_no_5xx      BOOLEAN NOT NULL DEFAULT true,
    evidence_dir       TEXT NOT NULL DEFAULT '',
    screenshot_path    TEXT NOT NULL DEFAULT '',
    summary_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(summary_json) = 'object'),
    duration_ms        INTEGER NULL CHECK (duration_ms IS NULL OR duration_ms >= 0),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_browser_verification_runs_worktree_time
    ON browser_verification_runs (worktree_key, created_at DESC);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS browser_verification_runs;
DROP TABLE IF EXISTS browser_intercept_rules;
DROP TABLE IF EXISTS browser_network_entries;
DROP TABLE IF EXISTS browser_console_entries;
DROP TABLE IF EXISTS embedded_browser_tabs;
```

### 8.2 Migration `2880`：`browser_tab_annotations`（Track C 独占）

新建文件：`looper/db/migrations/browser_tab_annotations.py`
- `name = "browser_tab_annotations"`
- `order = pending_order = 2880`
- 采用松耦合 `tab_id TEXT NOT NULL`（不声明指向 `2870` 的物理外键），保证 Track C 可与 Track B 完全并行开发、独立跑通数据库单测，且支持任意合入顺序。

```sql
CREATE TABLE IF NOT EXISTS browser_tab_annotations (
    annotation_id          TEXT PRIMARY KEY,            -- 'bta_' || 12位小写hex
    tab_id                 TEXT NOT NULL CHECK (char_length(btrim(tab_id)) BETWEEN 1 AND 64),
    worktree_key           TEXT NOT NULL CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    session_key            TEXT NULL,
    selection_mode         TEXT NOT NULL DEFAULT 'element'
                           CHECK (selection_mode IN ('element', 'region')),
    page_url               TEXT NOT NULL,
    page_title             TEXT NOT NULL DEFAULT '',
    css_selector           TEXT NOT NULL DEFAULT '',
    ax_role                TEXT NOT NULL DEFAULT '',
    ax_name                TEXT NOT NULL DEFAULT '',
    snapshot_ref           TEXT NULL,
    element_text_excerpt   TEXT NOT NULL DEFAULT '',    -- <= 300 字符，注入 Worker 前必套 untrusted fence
    viewport_rect_json     JSONB NOT NULL DEFAULT '{}'::jsonb
                           CHECK (jsonb_typeof(viewport_rect_json) = 'object'),
    crop_screenshot_path   TEXT NOT NULL DEFAULT '',
    severity               TEXT NOT NULL DEFAULT 'ux'
                           CHECK (severity IN ('bug', 'ux', 'copy', 'question')),
    comment_text           TEXT NOT NULL CHECK (char_length(btrim(comment_text)) BETWEEN 1 AND 2000),
    status                 TEXT NOT NULL DEFAULT 'open'
                           CHECK (status IN ('open', 'consumed', 'dismissed')),
    created_by             TEXT NOT NULL DEFAULT 'operator',
    consumed_by_session    TEXT NULL,
    consumed_by_dispatch   TEXT NULL,
    consumed_at            TIMESTAMPTZ NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((status = 'consumed') = (consumed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_browser_tab_annotations_worktree_status
    ON browser_tab_annotations (worktree_key, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_browser_tab_annotations_tab_status
    ON browser_tab_annotations (tab_id, status, created_at DESC);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS browser_tab_annotations;
```

### 8.3 `test_bridge_schema_db.py` 零破坏兼容方案（基于源码实证）

核查 `tests/test_bridge_schema_db.py` 后，确认历史桥接库（`v2.13.165` / `v2.13.180`）升级到最新 Schema 时必须满足以下 5 项硬不变量，Migration `2870` 与 `2880` 全部显式满足：

1. **Fresh DDL 与 Upgrade DDL 字节级等价**：`apply(conn, *, sql, state) -> bool` 直接执行同一个 `fresh_ddl` 常量并插入 `schema_migrations (name)`，确保升级库与全新库在 `structure(conn)`（表、列类型、默认值、约束名、索引定义）上完全一致，且与数据库 `LC_COLLATE`（`C` vs `en_US.utf8`）无关；
2. **零新增序列漂移（`sequence_state` 兼容）**：`2870` 与 `2880` 的全部 6 张新表均采用确定性前缀 `TEXT PRIMARY KEY`（`ebt_*`/`bce_*`/`bne_*`/`bir_*`/`bvr_*`/`bta_*`），不引入 `SERIAL`/`BIGSERIAL` 序列，也不在迁移阶段写入任何种子行，彻底规避 `sequence_state` 中 `last_value` 断言差异；
3. **零改动 19 张历史观测表**：不修改 `tasks`、`system_settings`、`chat_messages`、`task_user_gates`、`browser_profiles`、`browser_sessions`、`browser_actions` 等任何存量表列与历史行；
4. **`pending(conn)` 幂等且只读**：先查 `schema_migrations`，再以 `to_regclass(...) IS NOT NULL` 检查所有目标表存在性，不修改数据库状态（满足 `assert await witness(conn) == before and await structure(conn) == shape`）；
5. **返回类型注解与注册序守卫**：`apply` 显式标注 `-> bool`（通过 `test_every_migration_apply_reports_whether_it_did_work`），`order = pending_order = 2870 / 2880` 严格大于 `tests/fixtures/schema_migration_order.json` 历史基线，不改动任何历史迁移顺序。

---

## 9. 默认关闭门控、受影响冻结快照与安全/权限测试清单

### 9.1 默认关闭开关矩阵（`system_settings`）

| 开关键 | 默认值 | 关闭时行为保证 |
| --- | --- | --- |
| `browser.embedded.enabled` | `false` | 不注册 `/api/v1/browser/embedded_*`、`console_list`、`network_list`、`intercept_*`、`verify_*`、`cookie_import_chrome`；Manager 工具列表与 Prompt 逐字节不变；Electron 不创建额外浏览器 `WebContentsView`；Web 分屏隐藏 `Browser` Tab 且零启动请求 |
| `browser.annotations.enabled` | `false` | 不注册 `/api/v1/browser/annotation_*`；不挂载 `PageAnnotationOverlay` 与批注抽屉 |
| `browser.desktop.background_v2.enabled` | `false` | 不暴露 `desktop_get_app_state` / `desktop_wait` 工具，不改变现有 Mode C `tools.py` 工具列表与 Prompt 字节 |

### 9.2 受影响的冻结快照与契约测试清单

后续 4 条轨道实现 PR 在提交前**必须**全量通过以下冻结快照、契约与棘轮测试：

1. **Prompt 与默认关闭快照（零变更验证）**：
   - `tests/test_session_prompt_snapshots.py`
   - `tests/test_browser_settings_default_off.py`
   - `tests/test_desktop_default_off.py`
   - `tests/fixtures/manager_surfaces_off.json`、`tests/fixtures/work_mode_off.json`
2. **API 契约、OpenAPI 与权限分级**：
   - `tests/operation_levels.json` + `tests/test_tool_levels.py`
   - `tests/test_api_v1_document.py`（OpenAPI 3.1 闭集 Schema、无重复路由）
   - `tests/test_mobile_auth.py`（所有新增写操作均在 `_READ_ONLY_DENIED_OPS`）
3. **数据库迁移与历史桥接兼容**：
   - `tests/test_schema_migration_registry.py`
   - `tests/test_bridge_schema_db.py`（含 `C` 与 `en_US.utf8` locale + `v2.13.165`/`v2.13.180` 桥接升级）
   - `tests/test_browser_migrations_db.py`
4. **安全、隔离与权限专项测试清单（各轨道新增）**：
   - **Cookie 跨站防泄漏与脱敏**（`tests/test_browser_chrome_cookie_reader.py` + `tests/test_browser_cookie_import.py`）：
     - 拒绝通配符（`*.example.com`、`*`）、拒绝空域名、拒绝非白名单域名的 Cookie 混入；
     - 验证只读拷贝读取不锁 Chrome 原始 DB、不启动 Chrome 进程；
     - 验证响应体与错误日志 100% 不包含原始 Cookie 值或 Keychain 密钥。
   - **提示注入围栏与防跳转误点**（`tests/test_browser_expect_url_and_fence.py`）：
     - 验证 `snapshot`、`console`、`network` 错误预览与批注页面摘录 100% 经 `untrusted fence` 包装，伪造闭合标签被转义；
     - 验证页面跳转后携带 `expect_url` 的写动作 100% 返回 `url_mismatch` 且不触发底层点击/输入；
     - 验证 `intercept` 禁止拦截 SSO/登录主机且 Tab 关闭自动清理。
   - **批注消费幂等与权限隔离**（`tests/test_browser_annotations_db.py`）：
     - 验证并发 `annotation_inject` 仅成功消费一次（防重复注入 Worker），非操作者/群聊/只读移动令牌一律 `403`。
   - **Mode C 真后台安全与权限门控**（`tests/test_desktop_background_delivery.py` + `tests/test_desktop_doctor.py` + `tests/test_desktop_shortcut_policy.py` + `tests/test_desktop_macos_helper_build.py`）：
     - 验证 `postToPid` 投递不改变 `frontmostApplication`、不移动系统鼠标；
     - 验证浏览器 App（`com.google.chrome`、`com.apple.safari` 等）与禁入名单 App（Terminal、iTerm2、VS Code、1Password、System Settings 等）在 `get_app_state` / `wait` / `act` 中 100% 拒绝；
     - 验证 `AXSecureTextField` 在 `get_app_state` 与截图掩码中 100% 脱敏；
     - 验证危险快捷键拦截、`expected_binding_hash` 漂移拒绝、`SIGUSR1` 急停中断 `wait` 原语。
5. **编码棘轮与前端边界**：
   - `tests/test_asyncio_wait_for_ratchet.py`（全用 `asyncio.timeout`，禁用 `asyncio.wait_for`）
   - `tests/test_async_file_io_ratchet.py`（禁止事件循环阻塞文件 IO）
   - `tests/test_model_launch_ratchet.py` + `tests/test_model_use_launch_sites.py`（零未注册 LLM 调用）
   - `tests/test_gate_pagination_browser.py`（Browser stand-in guard：新增 Browser Tab 严格懒加载，不增加全局启动请求）
   - `tests/test_web_source_boundary.py` 与 `scripts/ci/check_changelog_fragment.py`

---

## 10. 量化验收门禁、可观测性与风险兜底

### 10.1 量化验收门禁

| 轨道 | 验收指标 | 目标阈值 |
| --- | --- | --- |
| **Track A** | Electron `WebContentsView` 分区隔离（跨 Profile Cookie/Storage 零泄露） | `100%` 隔离（单测 + Electron 实测验证） |
| **Track A** | Chrome 按域 Cookie 导入跨站过滤率 & 原始值响应泄露数 | 过滤率 `100%`；响应与日志原始值泄露 `= 0` |
| **Track A** | Web 降级模式空闲态（Tab 未激活）后台帧请求数 | `= 0` req/min |
| **Track B** | `@eN` AX Snapshot 相比整页视觉截图的上下文 Token 降幅 | `>= 80%`（常规管理后台页面实测） |
| **Track B** | `untrusted fence` 覆盖率（Snapshot + Console + Network + 批注摘录） | `100%`（含闭合标签逃逸负例） |
| **Track B** | `expect_url` 跳转漂移拦截准确率 | `100%`（返回 `url_mismatch`，底层写调用次数 `= 0`） |
| **Track B** | 全栈自验闭环（改代码 → 启服务 → 自验 → 发现 Console/5xx 报错自动修 → 复验通过） | 端到端实跑通过且证据目录完整落盘 |
| **Track C** | 页面元素批注采集→持久化→注入 Worker→标记 `consumed` 端到端延迟 | P95 `<= 500ms`；重复注入率 `= 0%` |
| **Track D** | `looper desktop doctor` 7 项体检准确率与 Aqua LaunchAgent 重启恢复时间 | 体检 7/7 准确；重启后 Socket 就绪 `<= 2.0s` |
| **Track D** | 后台 AX / `postToPid` 执行期间前台应用切换次数与用户光标位移 | 前台切换 `= 0` 次；光标位移 `= 0 px` |
| **Track D** | `desktop_wait` 收到 `SIGUSR1` 急停后的中断响应延迟 | `<= 200ms` |

### 10.2 核心可观测性指标

- **Track A**：`embedded_browser.tabs_active{backend_kind}`、`embedded_browser.human_takeover_total`、`embedded_browser.cookie_import_total{source, result}`。
- **Track B**：`browser.snapshot_chars_histogram{mode}`（对比 `full` vs `delta`）、`browser.expect_url_mismatch_total`、`browser.verify_runs_total{verdict}`、`browser.intercept_hits_total{action}`。
- **Track C**：`browser.annotations_created_total{selection_mode, severity}`、`browser.annotations_injected_total{result}`。
- **Track D**：`desktop.doctor_check_status{check}`、`desktop.act_delivery_path_total{path}`（`ax` / `post_to_pid` / `foreground_confirmed`）、`desktop.wait_outcome_total{outcome}`、`desktop.emergency_stop_latency_ms`。

### 10.3 风险分析与降级/回滚兜底

1. **Electron `WebContentsView` 崩溃或桌面端未连接**：
   - `EmbeddedBrowserManager` 监听 `render-process-gone` 自动记录崩溃事件并提示一键重载，绝不拖垮主窗口 `workspaceView`；
   - 桌面宿主离线时，Track B 自动降级至 Mode A Playwright 后端，Web 工作台自动降级至受控截图流视图，核心自验能力不中断。
2. **macOS Keychain 拒绝访问或 Chrome DB 结构变更**：
   - `browser_chrome_cookie_reader.py` 捕获 Keychain/SQLite 异常并返回可操作错误码（引导用户改用「登录浏览器」交互登录或手工按域导入 JSON），绝不挂起事件循环或破坏 Chrome 原始文件。
3. **目标原生 App 不响应 `CGEvent.postToPid`**：
   - `macos_ax_helper.swift` 在 `postToPid` 后经 AX 重读验证状态未变时，明确返回 `requires_foreground: true`，由操作者按 `expected_binding_hash` 显式授权单次前台动作，绝不静默抢焦点。
4. **一键开关降级与安全回滚**：
   - 将 `browser.embedded.enabled`、`browser.annotations.enabled`、`browser.desktop.background_v2.enabled` 置为 `false` 即可零停机回退至 v2.16.0 基线；
   - 数据库按逆序执行 `2880` → `2870` 的 `rollback_ddl` 即可干净删除新增表，零影响存量表与历史数据。
