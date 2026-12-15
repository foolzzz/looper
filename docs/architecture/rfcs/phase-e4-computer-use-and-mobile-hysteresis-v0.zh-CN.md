# Phase E4：Mode A 增量快照、Mode C 危险快捷键拦截与双端 UI 闭环、iOS 端连接迟滞防抖动（ERD v0）

## 1. 背景与目标

在前置阶段完成 Mode A 托管浏览器基础能力、Mode C macOS 原生桌面控制服务与策略引擎、以及 iOS 直连优先多端点路由的基础上，Phase E4 聚焦生产可用性的最后四项关键缺口：

1. **Mode A 增量快照（Incremental Snapshot Delta）**：长链路网页交互中重复调用 `browser_snapshot` 会向模型上下文重复注入大量未变化元素文本。本阶段新增按行比对的增量快照模式，默认关闭以保持向后兼容，显式开启 `delta: true` 时在同 URL 且低变化率下输出紧凑 diff，显著降低 token 消耗。
2. **Mode C 危险快捷键拦截（Dangerous Shortcut Guard）**：在操作系统驱动调用前增加 fail-closed 危险组合键黑名单校验，彻底阻断可能导致应用强退、锁屏、注销或系统级中断的组合键，防止模型或提示注入通过键盘事件破坏宿主环境。
3. **Mode C Web & `Looper.app` UI 最后一公里**：
   - 在 Web 设置页提供 Mode A / Mode B / Mode C 开关、`retention_days` 配置、`Looper.app` 内置的 `looper desktop-service` 启停控制面板，以及待审批的桌面应用授权与操作确认列表；
   - 在 Work 会话页顶部挂载按需显示的 `DesktopApprovalBanner`，使操作者无需离开当前对话即可一键批准或拒绝 Mode C 待审批请求；
   - 在 `Looper.app` 中封装 `DesktopServiceManager`，通过受限于 `local` 服务的预加载 IPC 桥接与 macOS 菜单栏托盘提供守护进程状态查询和一键启停。
4. **iOS `ConnectionManager` 端点迟滞防抖动（Endpoint Hysteresis）**：在边缘 Wi-Fi 环境下，直接按单次探测结果在 `direct` 与 `relay` 之间频繁切换会导致会话抖动。引入可注入时钟的 `EndpointHysteresisPolicy` 与 `EndpointHysteresisTracker`，通过连续健康探测阈值与回退冷静期消除乒乓切换。

---

## 2. 方案设计与关键接口

### 2.1 Mode A 增量快照（`looper/agents/browser/snapshot.py`, `sessions.py`, `tools.py`）

- **核心函数**：
  ```python
  def compute_snapshot_delta(
      prev_text: str,
      curr_text: str,
      *,
      prev_url: str,
      curr_url: str,
      churn_threshold: float = 0.6,
  ) -> tuple[str, bool]:
      ...
  ```
- **判定与输出规则**：
  - 首次快照（`prev_text` 为空）、URL 发生变化（`prev_url != curr_url`）或行级变化率超过阈值（`churn > churn_threshold`，默认 `0.6`）时，返回 `(curr_text, False)`（全量快照）；
  - 行级变化率口径：`churn = 1.0 - (unchanged_lines / max(len(prev_lines), len(curr_lines), 1))`，通过标准库 `difflib.SequenceMatcher` 精确计算 `unchanged` / `added` / `removed`；
  - 满足增量条件时返回 `(delta_text, True)`：头部包含 `unchanged: N` 与增删计数，正文中以 `- ` / `+ ` 逐行展示变更内容，完整保留 `[ref=eN]` / `[eN]` 元素引用标识；
  - `BrowserRuntime._ActiveSession` 按 `tab_id` 持久化上次快照的原始文本与 URL，但 `tab_snapshots[tab_id]` 始终保存完整 `PageSnapshot`，确保后续 `browser_click` / `browser_fill` 等按引用执行的交互不受影响；
  - `browser_snapshot` 工具 schema 新增可选布尔参数 `delta`（默认 `False`），保证现有调用方行为 100% 不变；增量文本仍经过 `fence_web_content` 包装以维持不可信网页内容隔离。

### 2.2 Mode C 危险快捷键拦截（`looper/agents/browser/desktop/policy.py`, `service.py`, `contract.py`, `tools.py`）

- **Fail-Closed 判定函数**：`is_blocked_key_combo(keys)` 支持字符串（如 `"cmd+q"`、`"Command + Option + Escape"`、`"ctrl-cmd-q"`、`"⌘Q"`）及字符串序列（如 `["cmd", "shift", "q"]`），将修饰键与功能键归一化为标准小写 token 集合（例如 `command`/`meta`/`super`/`⌘` → `cmd`，`option`/`opt`/`⌥` → `alt`，`control`/`ctl`/`⌃` → `ctrl`，`escape`/`⎋` → `esc`）后进行无序集合匹配。
- **内置拦截清单（不可移除）**：
  - `cmd+q`（含 `command+q`、`meta+q`）—— 退出当前应用
  - `ctrl+cmd+q` —— 锁定屏幕
  - `cmd+alt+esc` / `cmd+option+esc` —— 强制退出应用窗口
  - `cmd+shift+q`（含 `cmd+alt+shift+q`）—— 注销当前系统会话
  - `alt+f4` —— 关闭窗口 / 退出应用
  - `ctrl+alt+delete` / `cmd+ctrl+eject` / `cmd+ctrl+power` —— 系统级电源或会话中断
- **强制执行点**：
  - 在 `DesktopService._handle_act` 校验 `press` / `hotkey` 参数最前端执行拦截（先于白名单键检查、观察记录校验与任何 driver 调用），直接返回协议错误码 `dangerous_shortcut`（已注册至 `contract.RESPONSE_CODES`）；
  - 在 `DesktopToolRunner.call` 处理 `desktop_press` 时同步前置校验并返回 `code="dangerous_shortcut"`，确保双层纵深防御。

### 2.3 Mode C Web UI 与 Work 内联审批横幅（`web/`）

1. **`BrowserSettingsSection`（`web/src/components/browser-settings.tsx`）**：
   - 优先请求 `/api/v1/browser/settings_get`，在旧版服务端或浏览器总开关关闭（返回 404）时优雅回退至 `/api/v1/system/capability_settings`；保存时同步路由至 `/api/v1/browser/settings_update` 或回退端点，保持全部既有测试与确认弹窗流兼容。
   - 展示三模式开关：Mode A（托管浏览器）、Mode B（接管本地 Chrome）、Mode C（macOS 原生桌面控制 Computer Use）以及 `retention_days`。
   - 检测到 `window.looperDesktop?.desktopService`（位于 `Looper.app` 本地服务视图内）时，展示 `looper desktop-service` 实时状态（`运行中` / `未启动`）及一键 `启动桌面服务` / `停止桌面服务` 按钮。
   - 当 Mode A 与 Mode C 均开启时，拉取 `/api/v1/browser/desktop_pending_list` 展示待审批的应用授权（`grants`）与受控动作确认（`confirmations`），提供一键 `批准` / `拒绝` 按钮调用 `desktop_grant_decide` / `desktop_confirm`（携带 `expected_binding_hash`）。

2. **`DesktopApprovalBanner`（`web/src/components/desktop-approval-banner.tsx`）与 Work 页挂载（`web/src/pages/work.tsx`）**：
   - 挂载在 Work 中央会话栏顶部，轮询 `/api/v1/browser/desktop_pending_list`；
   - 当 Mode C 关闭（403/404）时自动停止轮询，当待审批条目为 0 时渲染为 `null`，不占用任何视觉空间；
   - 当存在待审批条目时，以紧凑高对比横幅呈现应用 bundle ID、权限范围 / 动作效果、安全字段或切前台标识，支持在不离开当前对话的前提下直接批准或拒绝。

### 2.4 `Looper.app` `DesktopServiceManager`（`desktop/`）

- 新增 `desktop/src/core/desktop-service-manager.ts`：
  - 复用 `locateLooperBinary` 解析本地 `looper` 可执行文件；
  - 严格使用 `execFile`（`status --json` / `stop --json`）与 `spawn(..., { detached: true, stdio: "ignore", shell: false })`（`serve`），杜绝任何 shell 字符串拼接；
  - 启动后短轮询 `status --json` 确认守护进程就绪，停止时调用 `looper desktop-service stop --json` 并在由本实例拉起时发送 `SIGTERM` 优雅回收子进程。
- **IPC 边界与安全门控**：
  - 在 `preload-workspace.ts` 暴露 `window.looperDesktop.desktopService`（`status()`、`start()`、`stop()`）；
  - 在 `main.ts` 的 IPC handler 中严格校验 `active.kind === "local"`，远程服务器视图调用一律拒绝，与 `worktree` 和 `terminal` 保持一致的最小权限边界；
  - 在 macOS Menu Bar Tray 菜单新增 `桌面控制服务 (Computer Use)` 状态展示与一键启停入口。

### 2.5 iOS `ConnectionManager` 端点迟滞防抖动（`mobile/ios/LooperKit/`）

- **`EndpointHysteresisPolicy`**（值类型，`Sendable`）：
  - `requiredConsecutiveSuccesses = 3`
  - `maxDirectLatencyMs = 400.0`
  - `minProbeSpacingSeconds = 10.0`
  - `fallbackDwellCooldownSeconds = 60.0`
- **`EndpointHysteresisTracker`**（线程安全，`Sendable`，支持可注入时钟 `now: () -> Date`）：
  - 在 `direct` 回退到 `relay` 时进入 60s dwell cooldown，冷静期内拒绝所有直连升级尝试，并重置连续成功计数；
  - 冷静期结束后，位于 `relay` 期间每次直连探测必须成功、延迟严格 `< 400ms` 且距上次有效探测间隔 `>= 10s` 才累加计数；任一探测失败或延迟 `>= 400ms` 立即归零重计；间隔不足 10s 返回 `.probeTooSoon` 不重复计数；
  - 连续达到 3 次合格探测后返回 `.promoteToDirect`，通知调用方静默切回 `direct` 端点。
- **`ConnectionManager` 集成**：
  - `resolveReachableEndpoint` 在处于 `relay` dwell cooldown 且配置有 `relay` 端点时优先维持 `relay` 避免边缘抖动，仅当 `relay` 自身不可达时再尝试直连兜底；连接成功后通过 `recordActiveEndpoint` 自动更新状态与冷静期；
  - 新增 `probeDirectForPromotion` 供后台探测流程按迟滞策略安全评估升级时机。

---

## 3. 边界条件与异常兜底

- **Mode A 增量快照**：若快照内容中存在 `[UNTRUSTED WEB CONTENT]` 注入标签，增量文本仍通过 `fence_web_content` 完整转义与截断；若 `max_chars` 截断生效，`truncated` 标志准确透传。
- **Mode C 快捷键拦截**：未知修饰键顺序、大小写混写、空格/连字符分隔、Unicode 符号（`⌘`/`⌥`/`⌃`/`⇧`/`⎋`）均被归一化拦截；失败或异常格式绝不绕过校验。
- **Web / Desktop 兼容性**：旧版服务端未暴露 `browser/settings_get` 或 `desktop_pending_list` 时静默降级，不影响既有浏览设置与 Work 页面行为；非本地服务视图下 `desktopService` IPC 拒绝执行。
- **iOS 并发与时间边界**：`EndpointHysteresisTracker` 内部使用 `NSLock` 保证 Swift 6 严格并发安全；非法/非有限延迟值（`NaN`/`∞`/负值）一律视为探测失败并重置计数。

---

## 4. 验证与验收标准

- **Python 后端**：`tests/test_browser_snapshot_delta.py`、`tests/test_desktop_shortcut_policy.py` 及既有 `test_browser*`、`test_desktop*`、`test_api_v1_document.py`、`test_tool_levels.py`、`test_changelog_fragment_check.py` 全量通过。
- **Web 前端**：`browser-settings.test.tsx`（含既有测试与新增 Mode C 设置/守护进程/审批用例）、`desktop-approval-banner.test.tsx` 及全量 `npm test -- --run && npm run build` 通过。
- **Desktop 客户端**：`desktop-service-manager.test.ts` 及全量 `npm test && npm run build` 通过。
- **iOS Swift Package**：`EndpointHysteresisTests.swift` 及全量 `swift test` 通过。
