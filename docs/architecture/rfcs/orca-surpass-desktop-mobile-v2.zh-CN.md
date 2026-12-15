# RFC：Wave 2 桌面端与原生移动端 v2 演进架构（Desktop Surpass + iOS M3/M4 + Mode M 模拟器验证驱动）

- **状态：** 设计定稿（Wave 2 架构蓝图，分轨落地：`W2-D1` / `W2-D2` / `W2-D3` / `W2-M1` / `W2-M2`）
- **适用范围：** `desktop/`（`Looper.app` Electron 桌面壳）、`web/`（工作台与 Quick Squad 交互）、`looper/agents/`（`task_files.py`、`task_roles.py`、`room.py`、`operator_chat`、`mobile_push.py`、`v1_domains/`）、`mobile/ios/`（`LooperKit` + `LooperApp` + `ShareExtension` + `AppIntents` + Mode M 验证驱动）
- **前置基础（`v2.15.84` 基线）：**
  - [总体架构文档](../agent-system.md)
  - [Looper Desktop 原生桌面工作台客户端 ERD](desktop-client-v0.zh-CN.md)
  - [桌面与工作台交互升级方案（UX-1 ~ UX-4）](orca-interaction-ux-v1.zh-CN.md)
  - [工作台双栏分屏、文件预览与实时 Web 设计预览（W1）](workbench-split-files-and-design-preview-v0.zh-CN.md)
  - [会话分叉、UI 隔离 OAuth 池与原生 CLI 接管（W2）](session-fork-oauth-and-cli-handoff-v0.zh-CN.md)
  - [Workbench Git & PR / CI 闭环面板（W3）](workbench-git-pr-ci-loop-v0.zh-CN.md)
  - [Phase E4：Mode A/C 与 iOS 端点迟滞防抖动](phase-e4-computer-use-and-mobile-hysteresis-v0.zh-CN.md)
  - [Looper 移动端架构与 iOS 原生应用设计（v0）](mobile-ios-v0.zh-CN.md)
  - [原生客户端真机发布与 TestFlight 流水线（W5）](native-clients-release-and-testflight-v0.zh-CN.md)

---

## 1. 背景与总体目标

在 `v2.15.84`（Phase E2–E5 与 Wave W1–W5）完成后，Looper 已具备双 `WebContentsView` 原生桌面壳 `Looper.app`、分屏工作台（对话 + Diff + 只读文件浏览 + 实时 Web 预览 + Git/PR/CI 闭环）、工作区原生 CLI 接管、Provider 多账号 OAuth 池与双端发布流水线。但在“高频开发工作站”和“离席移动指挥端”两大主战场上，仍存在决定体验上限的系统性代差：

1. **桌面终端与就地编辑尚未达到原生工作站级**：现有 `UX-4` 终端抽屉仅使用文本流模拟输出，缺少真实 VT100/ANSI 终端模拟器、动态行列 `SIGWINCH` 尺寸同步与多标签 PTY 会话；工作区文件浏览器目前仅支持只读预览，改一行配置或文档仍需跳出到外部编辑器。
2. **全局快捷入口与系统托盘仍偏“被动通知”**：`Option+Space` Quick Ask 仅支持纯文本发给默认管家，无法选择其他数字员工或活跃任务、不能粘贴截图或拖放文件，也无法就地审批待决 Gate；macOS 菜单栏托盘仅展示状态计数，缺少醒目的琥珀色待办徽标与直达审批动作；窗口缺少跨重启几何记忆、多窗口 Pop-out 独立分屏，以及基于用户聚焦态的防打扰静默通知策略。
3. **临时自定义角色与多人协作编排门槛偏高**：创建临时专项智能体或临时小队（如“实现者 + 安全审计员 + 文档整理员”）仍需多步配置场景管家或手工编写任务模板，无法在 10 秒内即拉即用并映射到现有的 `task_roles.py`、`AgentRoom` 与全角色中途引导（`delivery=steer`）。
4. **原生 iOS 客户端仍停留在 M1/M2 基础闭环**：移动端尚不支持多数字员工与多会话切换/分叉/中途引导、4 标签任务详情（对话 / Diff / 文件 / Git & PR）、包含 Mode C 与 Cost Hold 的统一审批收件箱、`EndpointHysteresisTracker` 后台周期直连升级探测、锁屏交互审批与跨端静默消警、原生语音输入以及 Share Sheet / App Intents；同时缺少一套可复现的自动化 Simulator 真 UI 验证驱动（Mode M）。

**Wave 2 核心目标**：以“桌面工作站超越 Orca 的日常操控效率 + 移动原生端与后端全能力对齐 + 自动化真机/模拟器端到端回归”为标准，分两条并行主干推进：

- **Part A — Desktop Surpass（桌面端 v2 & 工作台深度增强）**：真实 `@xterm/xterm` 多标签 PTY + Resize、超级 `Option+Space` Quick Ask、可操作 macOS 托盘、窗口记忆 + 多窗口 Pop-out + 聚焦感知静默通知、10 秒 Quick Squad（复用 `task_roles.py` + `AgentRoom` + 全角色 `delivery=steer`）与乐观锁 `tasks.file_write` 就地快编。
- **Part B — Native iOS M3/M4 & Mode M Simulator Verification Driver**：补齐 M3 功能对齐与 M4 iOS 平台深度能力，并以 `xcrun simctl` + macOS Accessibility（AX-tree）驱动构建零侵入的 Mode M 自动化模拟器验证体系。

---

## 2. 总体端云协同架构

```mermaid
flowchart TB
    subgraph DESKTOP["Looper Desktop v2 (Electron + React Workbench)"]
        TRAY["Actionable macOS Tray\n(Amber Badge + Direct Gate Actions)"]
        QA["Super Quick Ask (Option+Space)\n(Multi-Target + Image/File + Inline Gate)"]
        WIN["Main BaseWindow + Pop-out Windows\n(Bounds Persistence + Presence Tracker)"]
        XTERM["@xterm/xterm Multi-Tab PTY\n(Fit + WebLinks + Search + TIOCSWINSZ)"]
        QS["Quick Squad Launcher (10s)\n(Ad-hoc Role / Multi-Agent Team)"]
        EDIT["WorkFileExplorer Quick-Edit\n(Optimistic Lock tasks.file_write)"]
    end

    subgraph IOS["Looper Native iOS M3/M4 (SwiftUI + LooperKit)"]
        MCHAT["Multi-Manager / Session / Fork / Steer\n+ SFSpeechRecognizer Voice"]
        MTASK["4-Tab Task Detail\n(Chat / Diff / Files / Git&PR)"]
        MINBOX["Unified Inbox\n(User Gate + Client Confirm + Mode C + Cost Hold)"]
        MNET["ConnectionManager\n(EndpointHysteresisTracker Periodic Direct Probe)"]
        MEXT["APNs Interactive Actions + Silent Dismissal\n+ Share Sheet + App Intents"]
    end

    subgraph MODEM["Mode M Simulator Verification Driver"]
        SIM["xcrun simctl Control\n(boot / install / openurl / push / screenshot)"]
        AX["macOS AX-Tree Inspector & Actor\n(Accessibility Selectors + Assertions)"]
        SIM --- AX
    end

    subgraph SERVER["looper serve (Authoritative Control Plane)"]
        API["Operator v1 HTTP & SSE API\n(tasks.file_write / fork / steer / gate / desktop_confirm)"]
        ROLES["task_roles.py + AgentRoom\n(Typed Roles, Seats, Scope, Escalation)"]
        PUSH["mobile_push.py\n(APNs Interactive + Cross-Device Silent Collapse)"]
        PG[("PostgreSQL")]
        API --> ROLES
        API --> PG
        API --> PUSH
    end

    DESKTOP -- "Local Zero-Password / Remote TLS-Pinned HTTPS + SSE" --> API
    IOS -- "Direct-First / Relay HTTPS + SSE Last-Event-ID" --> API
    PUSH -- "APNs HTTP/2 (Interactive & Silent Dismissal)" --> MEXT
    PUSH -. "SSE Event: attention_resolved" .-> WIN
    MODEM -. "Drives iOS Simulator against Disposable Server" .-> IOS
```

---

## 第一部分：Desktop Surpass（桌面端与工作台 v2）

### 3. 真实 `@xterm/xterm` 多标签 PTY 与动态窗口尺寸同步（`W2-D2`）

#### 3.1 方案选型

| 维度 | 方案 A：`@xterm/xterm` + 现有 Python PTY 桥接扩展控制帧（推荐） | 方案 B：引入 `node-pty` 原生 C++ 扩展 |
|---|---|---|
| 跨 Electron 版本构建稳定性 | 零原生 C++ ABI 编译风险，macOS arm64 / x64 与 Electron 升级零摩擦 | 每次升级 Electron 需重建 `node-pty`，CI/签名公证复杂度高 |
| VT100/ANSI/256 色/TUI 兼容 | 完整支持 `vim`、`htop`、Claude/Codex/Agy 原生 CLI 交互与鼠标/快捷键 | 完整支持 |
| 动态 Resize（`SIGWINCH`） | 控制通道发送 JSON 帧触发 `fcntl.ioctl(fd, termios.TIOCSWINSZ, ...)` + `SIGWINCH`，延迟 `<5ms` | 原生支持 |

**决策**：采用方案 A。前端在 `web/` 接入 `@xterm/xterm`、`@xterm/addon-fit`、`@xterm/addon-web-links` 与 `@xterm/addon-search`，桌面主进程 `desktop/src/core/terminal-manager.ts` 保留零原生 ABI 依赖的 Python `pty` 桥接，升级为帧化控制协议。

#### 3.2 多标签 PTY 协议与 Resize IPC

- **桥接进程升级（`desktop/src/core/terminal-manager.ts`）**：
  - 将原先仅透传 `stdin -> pty` 的脚本升级为双路通道（标准数据流 + 独立控制管道 fd 3，或轻量长度前缀控制帧，默认选择独立控制 fd / 转义帧并严格二进制安全，避免普通用户输入误触发控制指令）。
  - 支持 `resize(sessionId, cols, rows)`：在子进程内校验 `cols in [20, 500]`、`rows in [5, 200]`，通过 `struct.pack("HHHH", rows, cols, 0, 0)` 调用 `fcntl.ioctl(master_fd, termios.TIOCSWINSZ, ...)` 并向子进程组发送 `SIGWINCH`。
  - 会话上限从全局 6 个扩展为 **每工作区最多 6 个标签、全应用最多 16 个活跃 PTY**；支持命名标签、按 `cwd` 分组、异常退出码回显与一键重启。
  - 安全边界不变：仅当 `activeServer.kind === "local"` 时启用；`cwd` 必须通过 `worktree-opener.ts` 同款真实目录、无 NUL、无软链逃逸校验；环境剔除 `LOOPER_OPERATOR_TOKEN` 等控制面凭据。
- **Preload 桥接扩展（`window.looperDesktop.terminal`）**：
  ```ts
  interface DesktopTerminalBridge {
    spawn(opts: { cwd: string; cols: number; rows: number; title?: string; initialCommand?: string }): Promise<{ ok: boolean; sessionId?: string; error?: string }>;
    write(sessionId: string, data: string): Promise<{ ok: boolean }>;
    resize(sessionId: string, cols: number, rows: number): Promise<{ ok: boolean }>;
    kill(sessionId: string): Promise<{ ok: boolean }>;
    list(): Promise<Array<{ sessionId: string; cwd: string; title: string; alive: boolean }>>;
    onData(cb: (sessionId: string, chunk: string) => void): () => void;
    onExit(cb: (sessionId: string, code: number | null) => void): () => void;
  }
  ```
- **前端多标签终端抽屉（`web/src/components/work-terminal-drawer.tsx`）**：
  - 顶部标签栏：`+ 新建终端`、关闭标签、`接管原生 CLI`（复用 W2 安全白名单 `resumeCommand`）、搜索框（`⌘F` 接入 `SearchAddon`）与清空缓冲区。
  - `ResizeObserver` 监听抽屉拖拽高度与窗口缩放，经 50ms 防抖调用 `FitAddon.fit()` 并下发 `terminal.resize(sessionId, term.cols, term.rows)`。
  - 主题联动：随工作台浅色/深色主题自动切换 `@xterm/xterm` 调色板；`WebLinksAddon` 点击链接时仅允许 `http://` / `https://` 并走外部安全打开。

---

### 4. 超级 `Option+Space` Quick Ask（`W2-D1`）

将原有单目标纯文本悬浮框升级为系统级全能指挥栏（`desktop/src/shell/quick-ask.html` + 主进程协调器）：

1. **多目标切换（Multi-Target Picker）**：
   - 呼出时缓存并异步刷新目标清单：默认管家（`manager`）、全部已启用数字员工（`managers.list`）与活跃任务（`tasks.work_list` / `tasks.select`），支持 `Tab` / `⌘1..⌘9` 或前缀 `@<alias>` 快速切目标。
   - 记住上次常用目标，同时提供「新建临时小队（Quick Squad）」快捷项。
2. **剪贴板截图粘贴与文件拖放（Clipboard Image & Drag-Drop）**：
   - 监听 `paste` 事件与 Electron `clipboard.readImage()`，支持直接 `⌘V` 粘贴截图；监听 `dragover`/`drop` 接收本地文件或文本片段。
   - 强制附件边界：单文件上限 `10 MiB`、单次最多 `5` 个附件、仅经主进程按受控白名单读取字节并编码提交至 `POST /api/v1/operator_chat/send` 的 `attachments` 字段（拒绝符号链接与特殊设备文件）。
3. **内联 Gate 审批（Inline Gate Approval）**：
   - 当当前活跃实例存在待处理条目（User Gate、Client Confirm、Mode C Desktop Approval、Cost Hold）时，Quick Ask 顶部自动折叠显示紧凑待办条（最多预览 3 条，带数字快捷键与 `批准 / 拒绝 / 填写回答` 展开区）。
   - 支持不切出当前正在编码的 IDE 窗口，按 `⌥Space` → 核对关键信息（含 Mode C `expected_binding_hash`）→ 一键批准 → `Esc` 秒回原应用。
4. **发送语义与跳转控制**：
   - `Enter`：后台静默发送，Quick Ask 显示紧凑确认回执（`已派发给 <目标>`）并在 900ms 后自动隐退，不抢占用户当前应用焦点；
   - `⌘Enter`：发送并立即聚焦主工作台跳转到对应会话/任务路由（`#work/manager/<id>` 或 `#work/task/<id>`）。

---

### 5. 可操作 macOS 托盘、窗口记忆、多窗口 Pop-out 与聚焦感知通知（`W2-D1`）

#### 5.1 可操作 macOS 菜单栏托盘（Actionable Tray）

- **动态图标状态机**：
  - `offline`：低对比灰态模板图标；
  - `idle`：标准单色 macOS Template Icon；
  - `running`：带运行态小圆点指示；
  - `attention`：当存在待处理 User Gate / Client Confirm / Mode C 审批 / Cost Hold 时，绘制高辨识度 **琥珀色待办徽标（Amber Attention Badge）** 并更新菜单栏标题计数（如 `● 2`）与 Dock Badge。
- **托盘直达动作菜单**：
  - 顶部动态段落列出最多 5 条最高优先级待审批条目，每条提供子菜单：`批准` / `拒绝` / `在工作台打开`；
  - 高风险或需要输入自由文本回答的 User Gate、以及需要核验安全字段的 Mode C 确认，在托盘菜单明确标注为 `打开核验并审批…`（跳转主窗口或 Quick Ask 内联卡），避免盲批；低歧义确定性审批（如明确选项的确认/批准）经绑定校验直接提交并刷新托盘状态；
  - 保留实例切换、Provider 账号池利用率摘要、`Desktop Service` 启停与 `检查更新…`。

#### 5.2 窗口边界持久化（Window Bounds Persistence）

- 在 `<userData>/window-state.json`（权限 `0600`、原子 rename 写入）持久化主窗口与各 Pop-out 窗口的 `{ x, y, width, height, isMaximized, displayId }`。
- 启动恢复前通过 Electron `screen.getAllDisplays()` 校验恢复矩形是否与至少一个当前在线显示器的 `workArea` 相交（至少保留 `120×80` 可见标题栏拖拽区）；若外接显示器已拔出，自动夹紧居中回主显示器，杜绝“窗口飞出屏幕外”问题。

#### 5.3 多窗口 Pop-out（独立分窗协同）

- 工作台顶栏与侧栏会话/任务右键菜单（及快捷键 `⌘⇧O`）支持 **Pop-out 弹出独立窗口**：
  - 允许将任意数字员工会话（`#work/manager/<id>/session/<sid>`）、任务工作台（`#work/task/<id>`）、Diff / 文件 / 实时预览检查器，或独立终端抽屉拆出为独立无冗余侧栏的二次 `BaseWindow`（URL 追加 `?popout=1` 精简外框）。
  - 所有同实例 Pop-out 窗口共享同一个 `session.fromPartition("persist:looper-<serverId>")`，复用同一套 HttpOnly Cookie、TLS 指纹钉扎与令牌注入，无额外登录开销。
  - 主进程维护 `WindowRegistry(windowId -> { serverId, route, focused })`，支持上限控制（默认最多 6 个 Pop-out 窗口防资源滥用），点击已有同路由 Pop-out 时直接聚焦而非重复创建。

#### 5.4 聚焦感知静默通知（Presence-Aware Quiet Notifications）

- 主进程结合 `BrowserWindow` / `BaseWindow` 的 `focus`、`blur`、`isVisible()` 与当前路由（由 `preload-workspace` 上报当前激活的 `managerId` / `taskId` / `route`）实时判定用户是否在看目标上下文：
  - **命中当前聚焦上下文**：若主窗口或任一 Pop-out 窗口正处于前台激活状态且停留在触发通知的同一任务/会话上，**静默抑制系统级横幅弹窗与提示音**，仅依赖界面内实时流与横幅更新；
  - **应用在后台或聚焦其他会话/其他应用**：发送原生 macOS `Notification`（支持点击直达对应路由或弹出对应 Pop-out 窗口）；
  - **全局勿扰/静默时段**：同步服务端 `proactive_delivery` 静默时段策略，静默期内仅保留琥珀色托盘与 Dock 徽标，不弹声音提示（除非命中 `critical` 级紧急熔断或人工显式测试推送）。

---

### 6. Quick Squad：10 秒临时自定义智能体与小队编排（`W2-D3`）

#### 6.1 产品目标与映射原则

操作者常在 10 秒内想拉起一个临时专家（如“只看并发竞态的代码审计员”）或 2–4 人的临时小队（如“后端实现 + 前端联调 + 安全复核”）直接围绕一个代码任务协同。设计硬约束：**绝不另起一套平行的多智能体运行时**，全部映射复用 Looper 既有、经过验证的三大底座：

1. **`looper/agents/task_roles.py`（自定义角色版本控制与边界约束）**：
   - Quick Squad 中声明的每个成员角色直接校验并物化为任务的 `TaskRole`（`RoleKind.WORK` 或 `RoleKind.REVIEW`、`Via.USER` 或 `Via.TEMPLATE`）；
   - 复用 `check_definition`、`allowed_profile`（严格受项目允许 Profile 白名单约束，拒绝非法/不可用 Profile）、`check_items`（仅加载已获授权的目录项），且绝不覆盖核心 `Boundaries` 与契约。
2. **`looper/agents/room.py`（`AgentRoom` 协作房间）**：
   - 小队成员自动按 `<role>@<step>` 坐席入驻任务专属 `AgentRoom`，沿用 `check_scope` 硬编码通信规则（Work 席位间可协作问答、对 Review 席位仅能答复问题禁止游说、Planner 纵览全局并承接升级、自动检测 ping-pong 死循环与接口漂移升级）。
3. **全角色 `delivery=steer`（受控中途引导扩展）**：
   - 既有实现中 `operator_chat_streams.py` 限制 `delivery=steer` 仅面向默认管家 `manager`。Wave 2 在保持原有默认关闭与安全围栏不变的前提下，将其统一扩展为全角色受控能力：
     - **目标覆盖**：默认管家、场景数字员工（`manager-<key>`）、任务规划者/任务管家（`task:<id>`）以及处于活跃运行态的小队成员席位（`task:<id>/agent/<agent_id>`）；
     - **前置门禁**：必须显式开启 `mid_turn_steer` 设置、调用方为操作者身份（`operator_only`）、禁止携带附件、目标运行时声明支持活跃会话注入（`supports_mid_turn_steer` / `WorkerPool.remind` / `codex_steer` / ACP 队列注入）；
     - **不支持时的显式降级**：返回类型化回执 `{"steer": "queued", "reason": "runtime_no_mid_turn_steer"}`，绝不静默丢消息或伪造已并入。

#### 6.2 Quick Squad 启动流程与接口契约

- **前端入口（`Work` 顶栏 & `Quick Ask` & 新建任务流）**：
  - 3 步 10 秒完成：① 选预设模板或快速添加 1–4 个成员（角色名 + `work`/`review` 类型 + 一句话职责 + Profile 胶囊）；② 输入共同目标与项目/工作区模式；③ 一键 **「立即组建并开跑」**。
  - 支持将顺手的临时小队一键另存为项目 `role_templates` / `workflow_preset`，形成复用沉淀。
- **后端编排入口（`POST /api/v1/tasks/quick_squad_create`）**：
  - `operator_only=True`、`risk="write"`、`level=ActionLevel.INSIDE`（遵循 `tests/operation_levels.json` 注册与只读移动设备拒绝清单）；
  - 单事务原子执行：校验项目与允许 Profile 集合 → 校验全部成员 `task_roles.check_definition` / `allowed_profile` → 创建任务并默认启用 `agent_room` → 写入全部初始 `TaskRole`（`Via.USER`）与 Planner 小队分工说明 → 可选立即启动（`auto_start: true`）；
  - 任一成员校验失败则整单回滚并返回字段级错误，不产生半成品任务。

---

### 7. 乐观锁工作区文件就地快编：`tasks.file_write`（`W2-D2`）

#### 7.1 为什么必须用乐观锁

任务运行或挂起期间，Worker 与操作者可能同时关注同一个 worktree 文件。若简单的覆盖写没有版本校验，操作者在旧快照上点保存会静默抹掉 Worker 刚刚提交的改动。

#### 7.2 接口契约与并发保护

- **端点**：`POST /api/v1/tasks/file_write`（新增于 `looper/agents/v1_domains/task_files.py`，实现位于 `looper/agents/task_files.py`）
- **权限与分级**：`operator_only=True`、`risk="write"`、`level=ActionLevel.MACHINE`；**绝不暴露为模型工具**；加入 `mobile_auth._READ_ONLY_DENIED_OPS`。
- **同步扩展 `tasks.file_read` 响应**：向后兼容新增可选只读字段 `sha256`（文件内容 64 位小写 hex 摘要）与 `mtime_ns`（纳秒级修改时间），供编辑器缓存基线版本。
- **请求体（closed schema）**：
  ```json
  {
    "task_id": "string",
    "path": "string (relative path)",
    "content": "string (UTF-8 text, <= 512 KiB)",
    "expected_sha256": "string (64-hex, required for existing files; null only when create_if_missing=true)",
    "create_if_missing": false
  }
  ```
- **响应体**：
  - 成功（`200 OK`）：`{"ok": true, "path": "...", "sha256": "<new-64-hex>", "bytes_written": 1234, "mtime_ns": 1730000000000}`
  - 版本冲突（`409 Conflict`）：`{"error": "file_conflict", "code": "conflict", "current_sha256": "<actual-64-hex>", "current_mtime_ns": ..., "message": "File changed on disk since last read."}`
- **安全与原子写入不变量**：
  1. 复用 `task_files.py` 既有 worktree 边界解析（已删除 worktree 直接拒绝，绝不回退主仓库）；
  2. 路径校验拒绝绝对路径、`..`、NUL 字节、反斜杠、`.git/` 下任意路径、以及 `task_git_pr.py` 同源敏感凭据路径（`.env`、`.env.*`、`*.pem`、`*.key`、`id_rsa`、`id_ed25519` 等默认拦截或需显式覆盖保护，防止误改密钥）；
  3. 逐级 `dir_fd` + `O_NOFOLLOW` 打开父目录与目标文件，校验 `S_ISREG` 与 `resolve().is_relative_to(resolved_root)`；
  4. 读取当前文件内容计算 `actual_sha256`，与 `expected_sha256` 恒定时间比对；不匹配立即返回 `409`；
  5. 同目录内 `O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW` 创建临时文件 → 写入 UTF-8 内容 → `fsync` → 保留原文件权限位 → 原子 `os.replace` 替换，并全部通过 `await asyncio.to_thread(...)` 在事件循环外执行。
- **前端交互（`WorkFileExplorer`）**：
  - 文本/代码/Markdown 文件预览头部提供 **`编辑`** 切换按钮、`⌘S` 保存与未保存脏态红点提示；
  - 命中 `409 file_conflict` 时，不丢弃用户草稿，弹出内联冲突栏提供「查看最新内容对比」与「以最新摘要重新加载/强制覆盖」双选；
  - 保存成功后提供可选轻量按钮 **`通知智能体已手动修改`**，一键发送带 `@path` 提示的消息到当前任务对话。

---

## 第二部分：Native iOS M3 / M4 与 Mode M 模拟器验证驱动

### 8. Native iOS M3：核心工作台能力对齐（`W2-M1`）

#### 8.1 多数字员工、多会话、分叉（Fork）与中途引导（Steer）

- **Fleet Manager 切换器（`ManagerChatView`）**：
  - 调用 `managers.list` 与 `operator_chat.targets` 渲染数字员工抽屉/顶栏胶囊（展示姓名、角色提示、在线/忙碌态与当日花费摘要）。
  - 展开单个员工可浏览全部命名会话（`manager_sessions.list`）与跨渠道线程（`operator_chat.sessions`），支持新建、重命名、归档、恢复与下拉分页加载更早消息。
- **消息长按分叉（Fork）**：
  - 长按任意已落盘消息弹出原生 Context Menu：`分叉新会话` → 调用 `POST /api/v1/operator_chat/fork_session`（传 `session_id`、`manager`、`up_to_message_id`）→ 自动跳转至新分叉会话。
- **运行中实时 Steer**：
  - 会话处于流式回复且后端 `can_steer == true` 时，发送按钮切换为带双态选择的 **「并入引导（Steer）」 / 「排队发送」**，直连 `operator_chat.send(delivery="steer")`，并在消息气泡显示 `已并入当前回合` / `已转排队` 回执徽标。

#### 8.2 4 标签任务详情视图（`TaskDetailView`）

在 `WorkbenchView` 点击任务后进入原生 4 段式详情页（`Picker(.segmented)` / 滑动手势切换）：

| 标签 | 数据源接口 | 核心移动端交互 |
| --- | --- | --- |
| **1. 对话与动态** | `tasks.get`、`operator_chat/messages`、SSE 流 | 实时任务规划者/子智能体（Worker/Reviewer）会话切换、语义化折叠工具卡、底部补充指令与 Steer |
| **2. 代码改动（Diff）** | `POST /api/v1/tasks/diff` | 文件改动汇总（`+N -M`）、移动端优化的等宽可横滚 Unified Diff、点击代码行添加行级意见并一键回传给智能体 |
| **3. 文件与产物** | `POST /api/v1/tasks/files_list`、`tasks/file_read` | 目录树筛选、Markdown 原生排版渲染、代码语法高亮、图片缩放预览、一键引用 `@path` 到对话 |
| **4. Git & PR** | `POST /api/v1/tasks/git_status`、`git_commit_push`、`pr_status`、`pr_create` | 分支与 `ahead/behind` 徽章、勾选文件提交并推送（遵循服务端敏感文件硬拦截）、PR 状态与 CI 检查清单、展开失败尾部日志并一键 **「交给智能体修复」** |

#### 8.3 统一审批收件箱扩展：Mode C 与 Cost Hold（`InboxView`）

扩展既有 `InboxView` 与 `/api/mobile/bootstrap` 聚合结构，使移动端单屏处理全部 4 类阻断操作者决策的待办：

1. **User Gates**：短号展示、单选/多选选项与自定义文本输入提交；
2. **Client Confirmations**：API Client 高危写请求审批与拒绝；
3. **Mode C Desktop Approvals**：拉取 `POST /api/v1/browser/desktop_pending_list`，卡片醒目展示应用 Bundle ID、权限级别（`read`/`control`）、动作效果（`activate`/`input`）与安全字段标记，审批时严格携带 `expected_binding_hash` 调用 `desktop_grant_decide` / `desktop_confirm`（绑定哈希过期返回冲突提示并自动刷新）；
4. **Cost Hold**：展示触发超限的任务/会话、当前已花费、预算上限与追加额度建议，支持一键「继续执行（放行本次）/ 保持暂停」。

> **只读设备门禁一致性**：当设备 `scope == "read_only"` 时，移动端在 UI 层将全部审批/提交/写按钮渲染为只读态并注明原因，后端仍保留 `403 device_read_only` 强制兜底。

#### 8.4 `EndpointHysteresisTracker` 周期直连升级探测

在 Phase E4 已交付的 `EndpointHysteresisPolicy` / `EndpointHysteresisTracker` 基础上，补齐 `ConnectionManager` 的完整后台状态机闭环：

- **调度时机**：仅当当前实例同时配置了 `direct` 与 `relay` 端点、App 处于前台活跃态（`scenePhase == .active`）且当前路由位于 `relay` 时启动周期探测任务；切后台或切回 `direct` 后自动取消，零多余电量消耗。
- **探测节奏与迟滞约束**：
  - 每次探测间隔 `>= 15s`（严格满足 `minProbeSpacingSeconds = 10.0`）；
  - 处于 60s `fallbackDwellCooldownSeconds` 期间跳过网络发包，避免边缘 Wi-Fi 频繁探测；
  - 探测请求仅发轻量 `GET /api/health`（带该实例 DER SHA-256 证书钉扎、超时 `1.5s`），测量端到端 RTT 传入 `tracker.recordDirectProbe(succeeded:latencyMs:)`；
  - 连续 3 次成功且 RTT `< 400ms` 返回 `.promoteToDirect` 时，先建立新 `direct` 通道验证凭据有效，再原子切换路由并由 `SSEClient` 携带 `Last-Event-ID` 无缝续接，**不中断正在进行的输入与阅读状态**。

---

### 9. Native iOS M4：锁屏交互、跨端静默消警、原生语音与系统扩展（`W2-M2`）

#### 9.1 APNs 锁屏交互审批与跨设备静默消警

- **可交互推送分类（`UNNotificationCategory`）**：
  - 为 `gate_opened`、`client_confirm`、`cost_hold`、`desktop_approval` 注册标准通知类别（`LOOPER_APPROVAL_V2`），提供快捷动作按钮（如 `APPROVE_ACTION`、`REJECT_ACTION`），**强制声明 `.authenticationRequired`（锁屏触发必须通过 Face ID / Touch ID / 锁屏密码鉴权）**；高风险或需自由文本输入的项仅提供 `OPEN_ACTION` 跳转 App 详情核验。
  - APNs payload 严格遵循隐私最小化：携带 `category`、`apns-collapse-id`（格式 `looper:<kind>:<entity_id>`）、`device_id`、`entity_kind`、`entity_id`、`binding_hash`（短摘要）及不含敏感正文的一行标题摘要。
- **跨设备静默消警（Cross-Device Silent Dismissal）**：
  - 当任一审批项在任意端（Web Dashboard、`Looper.app` 托盘/Quick Ask、iPhone A、飞书/Telegram）被解决或取消时：
    1. 服务端 `Broadcaster` 广播 `attention_resolved` 事件，`Looper.app` 与 Web 立即更新托盘徽标与横幅；
    2. `mobile_push.py` 向该操作者名下其余已注册 APNs Token 的活跃移动设备异步发送一条低优先级静默推送（`apns-push-type: background`、`apns-priority: 5`、`aps.content-available: 1`、自定义 `looper_dismiss: { kind, entity_id, collapse_id }`）；
    3. iOS `AppDelegate` 在后台回调 `didReceiveRemoteNotification` 中调用 `UNUserNotificationCenter.current().removeDeliveredNotifications(withIdentifiers: [collapseId])` 并同步更新 App Badge 计数，彻底消除“电脑上已经批了，手机锁屏还挂着 5 条过期通知”的割裂体验。

#### 9.2 原生语音输入（`SFSpeechRecognizer`）

- 在 `ManagerChatView` 与 `TaskDetailView` 输入框集成原生麦克风按钮（支持点击切换或按住说话）：
  - 基于 Apple `Speech` 框架（`SFSpeechRecognizer` + `AVAudioEngine`）实现流式实时转写；
  - 当设备支持离线识别（`recognizer.supportsOnDeviceRecognition == true`）时默认开启 `request.requiresOnDeviceRecognition = true`，音频绝不离开本机，兼顾低延迟与隐私；
  - 完整处理麦克风与语音识别权限拒收态（展示明确引导文案，不崩溃）、静音超时自动停止、以及中英混排标点插入输入框可编辑再发送（绝不自动盲发）。

#### 9.3 Share Sheet 与 App Intents（Siri / 快捷指令 / Action Button）

- **Share Extension（`mobile/ios/ShareExtension/`）**：
  - 主 App 与扩展通过 App Group（`group.<bundle-prefix>.looper`）共享受保护的 Keychain 访问组与轻量实例列表元数据（绝不向扩展暴露明文宿主机密钥，仅共享已配对实例的 `looper_dev_` Token 引用）；
  - 在 Safari、GitHub、截图预览或其他 App 唤起系统分享时，支持选择目标实例与目标数字员工/任务，附加简短指令并转发 URL、文本或图片附件，调用 `operator_chat.send` 完成后自动回退原应用。
- **App Intents（iOS 17+ `AppIntents` 框架）**：
  - `AskLooperIntent`（“向 Looper 提问”）：可绑定 iPhone Action Button 或 Siri 语音，直接把一句指令路由给全局管家并返回语音/卡片摘要；
  - `CheckLooperStatusIntent`（“查看 Looper 状态”）：调用 `/api/mobile/bootstrap` 返回运行中任务数与待审批数；
  - `OpenPendingInboxIntent`（“打开 Looper 待审批”）：深链直达 `Inbox` Tab。

---

### 10. Mode M：iOS Simulator 自动化验证驱动（`W2-M2`）

#### 10.1 定位与隔离原则

纯 `swift test`（`LooperKit`）只能覆盖协议与状态容器，无法验证真实的 SwiftUI 视图布局、键盘/手势交互、`looper://pair` 深链唤起、模拟 APNs 推送路由及深浅色视觉回归。为此引入 **Mode M（Mobile Simulator Verification Driver）**，作为专用于开发与 CI/本机回归的自动化验证驱动：

- **零生产污染硬规则**：Mode M **严禁**连接操作者运行中的 `:8767` 服务或读写 `~/.looper`；每次验证运行必须针对独立的临时 PostgreSQL 库、独立临时 `--runtime-root` 与独立非 `8767` 端口启动的一次性 `looper serve`。
- **与 Mode C 职责清晰分离**：Mode C 面向受控生产桌面操作（带人工审批与机器租约）；Mode M 面向 `Simulator.app` 沙盒内的自动化 App 验证，只操作指定 UDID 的 iOS Simulator 设备。

#### 10.2 双通道架构（`xcrun simctl` + macOS AX-Tree）

```text
Mode M Verification Runner (scripts/mobile/mode_m_driver.py 或 swift harness)
├── Control Channel 1: xcrun simctl (argv-only, no shell)
│   ├── boot / shutdown / status_bar override (固定时间 9:41、满格信号用于稳定截图)
│   ├── install <udid> <LooperApp.app> & launch / terminate
│   ├── openurl <udid> "looper://pair?url=http://127.0.0.1:<port>&code=<code>"
│   ├── push <udid> <bundle_id> <apns_payload.json>   (验证推送展示与深链跳转)
│   └── io <udid> screenshot <out.png>                (归档视觉证据)
└── Control Channel 2: Accessibility (AX-Tree) / XCUITest Bridge
    ├── 为所有核心 SwiftUI 控件建立稳定 `accessibilityIdentifier` 契约：
    │   - `tab.manager`, `tab.workbench`, `tab.inbox`, `tab.servers`
    │   - `manager.picker`, `composer.input`, `composer.send`, `composer.steer`
    │   - `task.segment.chat|diff|files|git`, `inbox.item.<id>.approve|reject`
    ├── 通过 Simulator 窗口 AX-Tree 查询/点击/文本输入或 XCUITest Runner 驱动交互
    └── 校验目标控件可见性、文本断言、错误态零闪退与日志无 fatalError
```

#### 10.3 标准端到端验证用例集（Mode M Suite）

| 用例编号 | 覆盖路径 | 通过标准 |
| --- | --- | --- |
| `M-E2E-01` | 一次性 `looper://pair` 扫码/深链配对 | 自动完成 `pair/exchange`、写入隔离 Keychain、3s 内进入主界面并展示服务器版本 |
| `M-E2E-02` | 多数字员工切换 + 新建/分叉会话 + 流式对话 | 切换至场景管家发送消息、触发长按 Fork 创建新会话、断言消息完整渲染 |
| `M-E2E-03` | 4 标签任务详情（Chat / Diff / Files / Git & PR） | 依次切换 4 个标签，验证 Diff 行级评论、Markdown 文件预览与 Git 状态展示无溢出 |
| `M-E2E-04` | 统一 Inbox（User Gate + Mode C + Cost Hold） | 端到端批准一条 Gate 与一条模拟待审批项，验证服务端状态变更且卡片从收件箱消失 |
| `M-E2E-05` | `simctl push` 模拟 APNs 通知与跨端消警 | 注入测试推送跳转目标详情；服务端标为已处理后验证静默消警清除已送达通知 |
| `M-E2E-06` | 深浅双主题截图归档 | 分别在 Light / Dark 外观下采集 4 个主 Tab 截图至临时工件目录供人工/视觉检查 |

---

## 11. 风险边界、兼容性与分阶段验收标准

### 11.1 安全与可靠性红线

- **零新开公网暴露面**：Desktop 仍通过本机零密码 `/api/sign_in_link` 或远端 TLS 指纹钉扎访问；`tasks.file_write` 与 `terminal` IPC 严格受 `operator_only` 及本机/worktree 目录边界约束。
- **异步无阻塞与超时规范**：所有后端文件写入、Git/CLI 进程调用严格走 `asyncio.to_thread` 或 `asyncio.create_subprocess_exec` + `asyncio.timeout(...)`，严禁引入 `asyncio.wait_for` 或在事件循环内同步阻塞 I/O。
- **向下兼容与渐进降级**：连接旧版服务端缺失 `tasks.file_write`、`tasks.quick_squad_create` 或 `desktop_pending_list`（返回 404）时，Desktop 与 iOS 静默隐藏增量按钮或降级为只读模式，绝不阻断核心对话与任务流。
- **Model Configurability（RFC 0001）**：本 RFC 全部改动均复用既有 `REGISTRY` 模型使用点与 `task_roles.allowed_profile` 机制，不新增任何硬编码模型调用。

### 11.2 验收清单

| 轨道 | 自动化测试 | 真实路径验证 |
| --- | --- | --- |
| **`W2-D1`（Electron Native）** | `desktop/` Vitest 全量（`window-state` 多屏夹紧、`tray-actions`、`presence-notifications`、`quick-ask` 附件与多目标校验） | `Looper.app` 真机打包 `--smoke-test` + `⌥Space` 呼出/粘贴截图/内联审批 + 托盘琥珀角标 + Pop-out 多窗实测 |
| **`W2-D2`（Workbench & xterm）** | `tests/test_task_files.py`（乐观锁 `200`/`409`、符号链接/敏感路径拒收）、`web/` Vitest（`@xterm/xterm` 多标签 Resize、`WorkFileExplorer` 编辑与冲突处理）、`test_api_v1_document.py`、`test_tool_levels.py` | 本机 `Looper.app` 打开真实 worktree 运行多标签 PTY（含 `vim`/原生 CLI + 拖拽 Resize）并就地编辑保存文件 |
| **`W2-D3`（Quick Squad & Steer）** | `tests/test_quick_squad.py`、`tests/test_operator_chat_steer.py`（全角色 steer 与不支持运行时降级）、`web/` Vitest | 独立临时服务 10 秒创建 2 成员小队（Work + Review），验证 `AgentRoom` 协作与中途 steer 注入 |
| **`W2-M1` / `W2-M2`（iOS M3/M4 & Mode M）** | `swift test`（`LooperKit` 覆盖 M3 模型、4-tab API、Mode C/Cost Hold Inbox、Hysteresis 周期升级、Silent Dismissal 路由）、`tests/test_mobile_push.py` | Xcode Simulator 上运行 Mode M 套件（`M-E2E-01` ~ `M-E2E-06`）并输出双主题截图，真机 `--verify-only` Archive 通过 |
