# Desktop Super Quick Ask、可操作菜单栏与在场感知免打扰（ERD）

## 1. 背景与目标

Looper Desktop 作为原生桌面工作站客户端，承载了全局快速呼出（`Option+Space` Quick Ask）、macOS 菜单栏状态托盘（Tray）以及系统级桌面通知（Notification）三大高频入口。现有实现已具备基础消息发送、单条门禁快捷批准、以及按窗口焦点与路由抑制通知的能力，但在高频日常使用中仍存在以下体验断点：

1. **Quick Ask 会话定向与连续交互不足**：目标选择器仅支持默认管家（Manager）与活动任务的 Planner，无法直接向已有的数字员工会话发送消息，也无法一键新建独立会话；切换目标依赖鼠标点击下拉框；同时存在多个待确认门禁时只能看到第一条且缺乏快捷驳回；发送后窗口自动关闭，用户若想快速瞄一眼回复必须切回主窗口。
2. **菜单栏托盘可操作性有限**：`Running Tasks` 仅显示计数并跳转 `#work`，无法直接看到正在运行的任务列表或一键停止异常任务；待确认门禁子菜单只有“批准”与“打开详情”，缺少直接“驳回（Reject）”操作。
3. **通知免打扰缺少在场状态与突发合并**：现有通知抑制仅判断窗口焦点与哈希路由，未结合系统空闲时长（`powerMonitor.getSystemIdleTime()`）区分“正在专注使用 Looper”与“人已离开工位但窗口停留在焦点”；同时缺乏按事件类别的突发合并（Coalescing），多任务并发结束或连续 attention 刷新时易产生桌面弹窗风暴。

本文档定义上述三项能力的架构方案、接口契约、边界兜底与验收标准，且严格约束改动在 `desktop/` 客户端层，复用现有后端 v1 API，不新增服务端破坏性变更。

---

## 2. 总体方案设计

```mermaid
flowchart LR
    subgraph QuickAsk["Quick Ask 悬浮窗 (quick-ask.html)"]
        QA_T["目标切换 (Session / +新建会话 / Task)<br/>Tab / Ctrl+Tab 键盘循环"]
        QA_G["多门禁切换 (1/N ◀ ▶)<br/>批准 (⌘Y) / 驳回 (⌘⇧N)"]
        QA_W["守候回复模式 (⌥↵)<br/>1.5s 轮询 · 最长 30s"]
    end

    subgraph Main["Electron Main Process (main.ts)"]
        IPC["IPC Bridge (preload-shell.ts)"]
        TRAY["Tray Builder (tray-controller.ts)<br/>运行中任务子菜单 + 门禁驳回"]
        DND["Presence & Coalescing Policy<br/>(notification-policy.ts)"]
        PM["powerMonitor.getSystemIdleTime()"]
    end

    subgraph Server["Looper Server (Existing /api/v1/*)"]
        API_S["operator_chat/* & manager_sessions/*"]
        API_T["tasks/page & ops/task_control/stop"]
        API_G["ops/gates/list & ops/gates/reply"]
    end

    QA_T --> IPC
    QA_G --> IPC
    QA_W --> IPC
    IPC --> API_S
    IPC --> API_G
    Main --> TRAY
    TRAY --> API_T
    TRAY --> API_G
    PM --> DND
    DND --> Main
```

### 2.1 Super `Option+Space` Quick Ask

#### 2.1.1 会话目标与即时新建会话
- **目标集合扩展**：`looper-shell:quick-ask-targets` 聚合以下四类可发送目标：
  1. **即时新建会话（`kind: "new-session"`）**：置顶于数字员工分组中，中英文分别显示 `+ 新建数字员工会话` / `+ New Session`。
  2. **默认/场景管家（`kind: "manager"`）**：来自 `/api/v1/operator_chat/targets`。
  3. **活跃数字员工会话（`kind: "session"`）**：并行拉取 `/api/v1/operator_chat/sessions` 与 `/api/v1/manager_sessions/list`，合并命名会话元数据与消息会话记录，过滤掉 `state === "archived"` 的已归档会话，按最近活跃时间倒序取前 10 条。
  4. **进行中的任务 Planner（`kind: "planner"`）**：来自 `/api/v1/operator_chat/targets`。
- **即时新建会话路由**：当选中 `kind: "new-session"` 发送消息时，主进程先调用 `POST /api/v1/manager_sessions/create`（自动生成符合 `normalize_name` 规则、长度 ≤ 40 的会话名；若遇到重名则附加时间后缀重试；若服务端版本较旧或达到活跃会话上限则无缝降级为唯一 `session-qa-*` 线程 ID），再将消息发送至该新建 `session_id`，并向渲染层返回 `{ ok, sessionId, messageId }`。
- **最近消息加载**：`looper-shell:quick-ask-messages` 对 `kind: "new-session"` 直接返回空消息；对 `kind: "session"` 直接携带该 `sessionId` 请求 `/api/v1/operator_chat/messages`；其余沿用既有逻辑。

#### 2.1.2 全键盘目标循环
- 当输入框 `#prompt` 内容为空时，按 `Tab` / `Shift+Tab` 在全部可选目标之间循环切换（首尾回绕），不移出输入焦点。
- 无论输入框是否为空、焦点在 Quick Ask 内何处，按 `Ctrl+Tab` / `Ctrl+Shift+Tab` 均可随时前后循环目标。
- 切换后立即更新 `<select>`、刷新最近消息预览、保持焦点在 `#prompt`，并在状态栏（含 `aria-live="polite"`）清晰播报当前目标与位置（如 `目标：数字员工 · 会话名称 (2/6)`）。

#### 2.1.3 多门禁切换与批准/驳回
- **拉取上限**：`fetchWaitingUserGates` 在主进程轮询与 Quick Ask 查询中提升至 `limit: 10`（托盘菜单仍截取前 3 条，保持菜单紧凑）。
- **紧凑分页器**：当 `pendingGates.length > 1` 时，在 `#gate-banner` 显示 `◀`、`1/N`、`▶` 切换控件；数据刷新时优先按 `taskId + step` 保持当前查看项。
- **驳回（Reject）能力**：
  - 在 `#gate-banner` 操作区新增 `驳回 / Reject` 按钮，与 `批准 / Approve` 并列。
  - 点击 `驳回` 或按 `⌘⇧N` 时，若回复输入栏尚未处于驳回模式，则展开 `#gate-reply-row` 并切换为驳回态（占位符提示输入驳回原因，或直接再次按 `⌘⇧N` / `Enter` 提交默认驳回文案）；提交时若用户输入了自定义理由则发送理由，若留空则优先选用门禁的显式拒绝选项（如 `Reject` / `驳回`）或发送清晰本地化驳回说明（`已通过快速提问驳回` / `Rejected from Quick Ask`）。
  - 门禁横幅可见时，支持 `⌘Y` 一键批准当前门禁（若该门禁存在多选/自由输入且无安全单项批准项，则自动展开并聚焦快速回复输入框）。
  - 为避免 macOS 应用菜单中 `Window → New Pop-out Window`（`CommandOrControl+Shift+N`）在 Quick Ask 聚焦时抢占 `⌘⇧N`，主进程菜单回调在检测到 `quickAskWindow.isFocused()` 时改为向 Quick Ask 发送快捷键事件 `looper-shell:quick-ask-shortcut`。

#### 2.1.4 守候回复模式（Watch Reply Mode）
- 支持通过 `⌥↵`（`Alt+Enter`）直接触发守候发送，或在底部操作栏点击轻量化 `⌥↵ 守候 / Watch` 开关切换默认行为。
- 启用守候发送后：
  - 发送成功后不自动隐藏 Quick Ask 悬浮窗；若目标是新建会话，自动切换到刚创建的 `sessionId` 并刷新目标列表。
  - 启动 `1.5s` 间隔、最长 `30s` 的轮询，调用 `getQuickAskMessages` 刷新 `#recent-box`，展开最新助手回复的多行可读视图。
  - **立即终止条件**（满足任一即清理定时器，杜绝泄漏与后台无效请求）：
    1. 检测到新到达的助手消息（非 `user` / `operator` 角色且为发送后的新消息）；
    2. 达到 30s 超时上限（提示仍在后台处理）；
    3. 悬浮窗隐藏/失焦/关闭（主进程在 `hide` / `blur` 时通知渲染层 `looper-shell:quick-ask-hidden`，渲染层同时监听 `visibilitychange` 与 `blur`）；
    4. 用户主动切换目标或发起下一条发送。

#### 2.1.5 完整中英文（`zh` / `en`）本地化
- `quick-ask.html` 中所有静态标签、分组名、按钮文案、快捷键提示、占位符、`aria-label`、状态提示均随桌面 `locale`（`appearance-store.ts`）动态更新。

---

### 2.2 可操作 macOS 菜单栏托盘（Actionable Tray）

#### 2.2.1 运行中任务子菜单（Running Tasks Submenu）
- 扩展 `TrayStatusInput` 增加可选字段：
  ```ts
  runningTasks?: Array<{
    taskId: string;
    name: string;
    projectName?: string | null;
    status: string;
  }>;
  ```
- 扩展 `TrayMenuAction` 增加 `{ type: "stop-task"; taskId: string }`。
- 当 `reachable` 为真且 `runningTasks` 非空时，托盘渲染 `运行中任务 (N)` / `Running Tasks (N)` 子菜单，最多列出前 8 个任务；每个任务项展开二级子菜单：
  - `在工作台打开` / `Open in Workbench` → `open-workbench`（路由 `#work/task/<encodeURIComponent(taskId)>`）
  - `停止任务` / `Stop Task` → `stop-task`（主进程调用 `POST /api/v1/ops/task_control/stop`，完成后立即触发 `pollSummaryNow()` 刷新托盘；失败时降级跳转至该任务页）
  - 底部提供 `打开全部运行中任务…` / `Open All Running Tasks…` 快捷入口（`#work`）。
- 当 `runningTasks` 未提供或为空时，保持既有单行 `运行中任务: N` / `Running Tasks: N` 展示，向后兼容旧调用与低版本服务端。
- 主进程在 `pollSummaryNow()` 轮询周期内并行调用 `POST /api/v1/tasks/page`（`{ group: "in_progress", limit: 8 }`）获取运行中任务列表（旧服务端不支持时静默降级为空数组）。

#### 2.2.2 门禁驳回动作（Gate Reject）
- 扩展 `TrayMenuAction` 增加：
  ```ts
  {
    type: "reject-gate";
    taskId: string;
    step: string;
    text: string;
    agendaItemId: string | null;
    option: string | null;
  }
  ```
- 在 `TrayGateItem` 上可选记录 `quickRejectOption?: string | null`（由 `findSimpleRejectOption` 从单个开放议题选项中识别明确拒绝项）。
- 每个待确认门禁子菜单依次展示：
  1. 问题摘要（若存在，禁用态展示）
  2. `批准 (...)` / `Approve (...)`（存在安全单项批准选项时显示）
  3. `驳回` / `Reject`（优先使用 `quickRejectOption`，否则使用清晰本地化文案 `"已从桌面菜单栏驳回"` / `"Rejected from Desktop Tray"`）
  4. `打开详情` / `Open Gate`（跳转 `#tasks/<taskId>`）
- 主进程 `executeTrayAction` 对 `reject-gate` 调用与 `approve-gate` 相同的 `replyToGate` 接口并立即刷新状态；若调用失败（例如门禁状态已变更），自动打开主窗口定位到该任务详情页。

---

### 2.3 在场感知空闲与突发合并免打扰（Presence-Aware Idle & Coalesced DND）

#### 2.3.1 在场空闲感知抑制策略
在 `desktop/src/core/notification-policy.ts` 中扩展 `NotificationSuppressionInput` 及 `shouldSuppressForFocusedWindows` 入参，增加可选 `systemIdleSeconds?: number`（由主进程通过 Electron `powerMonitor.getSystemIdleTime()` 读取）：

| 窗口焦点与系统空闲状态 | `chat` / `task` / `attention` | `gate` | `generic` |
|---|---|---|---|
| 无任何 Looper 窗口聚焦 | **不抑制**（立即推送） | **不抑制**（立即推送） | **不抑制** |
| 窗口聚焦且 `idle >= 180s`（离开工位） | **不抑制**（立即推送） | **不抑制**（立即推送） | **不抑制** |
| 窗口聚焦且 `(idle ?? 0) < 60s`（正在专注使用 Looper） | **完全抑制**（零噪音） | 查看 `#work`、`#gates` 或目标匹配的 `#tasks/<id>` 时抑制；其余路由不抑制 | 仅当路由精确匹配时抑制 |
| 窗口聚焦且 `60s <= idle < 180s`（短暂未操作/阅读态） | 沿用按路由精确抑制规则 | 查看 `#gates`、`#work`（非定向任务门禁）或匹配任务时抑制 | 仅当路由精确匹配时抑制 |

- 边界处理：负值或非有限数 `NaN`/`Infinity` 归零按 `0` 处理；`powerMonitor.getSystemIdleTime()` 异常时安全回退为 `undefined`（避免阻断通知或崩溃）。

#### 2.3.2 突发事件合并器（`NotificationCoalescer`）
- 在 `desktop/src/core/notification-policy.ts` 导出纯逻辑、可单测的 `NotificationCoalescer` 类：
  - 默认合并窗口 `DEFAULT_COALESCE_WINDOW_MS = 15_000`（15 秒），按 `eventKind`（`gate` / `attention` / `task` / `chat` / `generic`）独立计窗，支持注入自定义 `now` 时钟用于确定性单测。
  - `check(eventKind, nowMs?)` 返回 `{ allow, suppressedCount, burstCount, remainingMs }`：窗口内首条放行（`allow: true`），窗口内后续同类型事件合并抑制（`allow: false`），超过窗口时长后自动开启新窗口。
  - 提供 `getSuppressedCount(eventKind, nowMs?)` 与 `reset(eventKind?)` 方法便于状态观测与测试复位。
- 在 `main.ts` 中 `dispatchQuietAwareNotification` 先执行在场抑制判断，再经过 `NotificationCoalescer.check(eventKind)`；被在场策略静默的事件不消耗合并窗口配额，确保突发多事件在每个 15 秒窗口内至多弹出 1 条同类型系统通知。

---

## 3. 边界条件与异常兜底

1. **后端接口版本兼容**：对 `/api/v1/manager_sessions/list`、`/api/v1/manager_sessions/create`、`/api/v1/tasks/page` 均采用 `try/catch` 与状态码兜底，旧版本服务端不可用时静默降级为既有能力，不中断 Quick Ask 或托盘渲染。
2. **远程服务器与 TLS 固定证书**：主进程新增 API 请求统一复用 `local-auth.ts` 导出的 `directHttpRequest`，完整继承 Bearer/Cookie 认证与 DER SHA-256 证书固定校验，不绕过安全链路。
3. **窗口生命周期与轮询清理**：Quick Ask 守候回复定时器在窗口 `hide`、`blur`、`closed`、目标切换、收到回复、超时 6 种场景下均保证清理，防止僵尸轮询。
4. **快捷键冲突防护**：`⌘⇧N` 在 Quick Ask 聚焦时路由给门禁驳回，在主窗口聚焦时保持新建独立窗口（Pop-out Window）语义不变。

---

## 4. 验收与测试计划

1. **核心单测（Vitest）**：
   - `desktop/src/core/notification-policy.test.ts`：覆盖活跃聚焦（`< 60s`）全抑制 `chat`/`task`/`attention`、聚焦看 `#work`/`#gates` 抑制 `gate`、离开工位（`>= 180s`）与未聚焦及时放行、半空闲（`60-179s`）路由级抑制，以及 `NotificationCoalescer` 15 秒突发合并、跨类别独立窗口、窗口过期重置与手动 `reset`。
   - `desktop/src/core/tray-controller.test.ts`：覆盖运行中任务子菜单（含 8 条上限截断、打开 `#work/task/<id>`、嵌套 `stop-task` 动作、空列表降级）、门禁子菜单中 `reject-gate` 动作（含显式拒绝选项识别与默认本地化驳回文案）以及 `zh`/`en` 全量本地化校验。
2. **类型与构建验证**：
   - `cd desktop && npm test` 全量通过；
   - `cd desktop && npm run typecheck && npm run build` 零错误通过；
   - `uv run --extra test python -m pytest tests/test_changelog_fragment_check.py -q` 通过。
