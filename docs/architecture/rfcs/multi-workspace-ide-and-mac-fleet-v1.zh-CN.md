# ERD：Multi-Workspace IDE 工作台与 Looper Mac App 实时多 Agent 脉搏（v1）

- **状态**：已确认实施（Approved）
- **关联文档**：[session-first-bot-workers-v1.zh-CN.md](./session-first-bot-workers-v1.zh-CN.md)
- **分支与隔离目录**：`codex/multi-workspace-ide-mac`

## 1. 背景与目标

当前 Looper Web 工作台与 Mac 桌面客户端（`desktop/`）在并行操控多个 Bot 与子 Worker 时存在四个明显体验断层：
1. **实时动作不可见**：后台运行的 Worker 正在执行哪条命令、修改哪个文件、耗时多久，必须逐层点进详情才能看到；
2. **单视图串行切换**：切换会话会卸载旧视图，缺乏 IDE 级的保活多标签页与并排分屏/网格总览体验；
3. **Mac 原生顶栏与菜单栏过粗**：`desktop/src/shell/shell.html` 顶栏与 `tray-controller.ts` 仅依赖轮询显示 `Running N` 数字，未实时消费 SSE Worker 动作流；
4. **Worktree 与终端割裂**：已有的原生 PTY 终端（`DesktopTerminalManager`）与本地 IDE 打开器（`worktree-opener.ts`）未围绕当前聚焦工作区自动联动。

本方案分三层打造对标 Orca / Cursor 的 **Multi-Agent IDE Workbench**：
- **后端实时微状态与 Fleet Pulse 聚合接口**（`live_workers.py` + `POST /api/v1/fleet/pulse`）；
- **Web 多工作区 IDE 标签栏、保活分屏网格（单窗 / 双栏 / 四宫格）与 Agent 树内联实时微状态**；
- **Looper Mac App 原生顶栏 Live Fleet Strip、Menu Bar 实时进度菜单、以及 `⌥Space` Quick Ask 目标路由预览**。

## 2. 后端实时状态与 `fleet.pulse` 接口

1. **Worker 实时微状态（`looper/agents/live_workers.py` & `looper/agents/v1_domains/live_workers.py`）**：
   - 在 `_LiveHandle` 内存态维护 `current_activity`（简洁动作摘要，如 `pytest tests/...`、`edit api.py`、`@reviewer align`）、`current_activity_kind`（`tool | thinking | assistant | room | idle | null`）和 `current_activity_started_at`（ISO 时间戳）；
   - 在 `append_event` / `_publish_delta` 收到 `tool`、`thinking`、`room`、`done`、`error` 事件时自动刷新，并随 `serialize_worker` 与 `live_worker.state` SSE 事件实时广播。
2. **Fleet Pulse 快照接口（`looper/agents/v1_domains/fleet_pulse.py`）**：
   - `POST /api/v1/fleet/pulse`（`operationId: fleet.pulse`，level `inside`，operator-only）：
   - 单次低延迟（`< 15ms`）聚合返回 `server_time`、`summary`（`working_sessions`、`active_workers`、`needs_you_sessions`、`waiting_gates`）、`active_sessions`（上限 50）与 `active_workers`（附实时 `current_activity` 与 `current_activity_started_at`），供 Web IDE 与 Mac 壳层首屏建连和断线重同步使用，稳态全量走 SSE 增量刷新。

## 3. Web Multi-Workspace IDE 架构（`web/src/`）

- **持久化多工作区状态（`web/src/lib/workspace-tabs-store.ts`）**：
  - 存储键 `looper.ide.workspaces.v1`，管理打开的工作区标签（`id`, `sub`, `title`, `botId`, `botName`, `projectId`, `pinned`, `unread`, `runtimeState`）及布局模式（`single` | `split-2` | `grid-4`）；
  - 支持快捷键与操作：`⌘T` 新建标签、`⌘W` 关闭、标签直跳、布局切换与焦点 pane 跟踪。
- **IDE 工作区标签栏（`web/src/components/work-ide-tab-bar.tsx`）**：
  - 展示活跃工作区 Tab、实时呼吸灯（`bg-success` 执行中、`bg-warning` 待确认、`bg-primary` 后台未读）、布局切换器（单窗 / 双栏并排 / 四宫格）、一键「在 IDE 打开 Worktree」与独立弹窗 Popout 按钮。
- **实时多 Agent 脉搏条（`web/src/components/work-fleet-pulse-bar.tsx`）**：
  - 仅挂载于 `WorkPage`（绝不在 `/#gates` 触发请求，严格守住 `test_gate_pagination_browser.py`）；
  - 展示所有在跑 Bot/Worker 的实时胶囊（`⚡ Bot › seat: tool (12s)`），点击直接聚焦，`Shift+点击` 直接在右侧分屏并排打开。
- **递归 Agent 树内联实时微状态（`web/src/components/work-session-tree.tsx` & `work-task-agents.tsx`）**：
  - 订阅 `realtimeHub` 的 `live_worker.state` / `live_worker.delta`，在每个 Worker 节点行内直接呈现当前工具/命令摘要与秒级耗时，不点进二级页面也能一眼看清全局进度。
- **保活多窗格（`web/src/pages/work.tsx`）**：
  - 保留最近活跃的最多 4 个工作区 Pane 挂载状态，支持 `single` / `split-2` / `grid-4` 无闪断切换与并排监控；底部原生 PTY 终端抽屉自动同步当前焦点工作区/Worker 的隔离 Worktree 目录。

## 4. Looper Mac App 原生体验升级（`desktop/src/`）

- **主进程实时 Fleet 聚合器（`desktop/src/core/fleet-pulse.ts`）**：
  - 消费 `/api/v1/fleet/pulse` 与 `sse-client.ts`（`live_worker.state`、`live_worker.delta`、`gate.changed`、`task.changed`），250ms 节流合并后通过 `shell:fleet-pulse` 推送到顶栏与 Tray，避免高频 token delta 拉高 IPC CPU；
- **36px 原生顶栏 Live Fleet Strip（`desktop/src/shell/shell.html`）**：
  - 将静态 `Running N` 升级为可点击的实时 Agent 胶囊流与可展开浮层（支持一键定位主窗口工作区或通过 `PopoutWindowManager` 独立副屏窗口打开，以及一键 `+ 工作区`）；
- **Menu Bar 实时进度菜单（`desktop/src/core/tray-controller.ts`）**：
  - 菜单栏标题与下拉列表展示每个运行中 Bot/Worker 的实时动作微状态与耗时，提供「在主窗口打开 / 独立窗口打开」与门禁一键审批；
- **`⌥Space` Quick Ask 目标预览（`desktop/src/shell/quick-ask.html`）**：
  - 支持在全局悬浮框内切换目标（`秘书（自动路由）` 或指定 Bot / 活跃会话）并即时预览路由提示。

## 5. 验收与安全边界

- **Browser Stand-in 守卫**：`/#gates` 不新增任何 `/api/v1/*` 请求；
- **安全边界**：绝不在 `Looper.app` 运行时覆写 `/Applications/Looper.app/Contents/Resources/app.asar`；
- **验收**：后端 pytest（含 `fleet.pulse`、Worker 微状态、PG18 `test_work_mode_off_freeze`）全绿；Web `npm run build` + 全量 `npx vitest run` 全绿；Desktop `npm run typecheck && npm test` 全绿；独立只读 UX Evaluator 审计 P0/P1 清零。
