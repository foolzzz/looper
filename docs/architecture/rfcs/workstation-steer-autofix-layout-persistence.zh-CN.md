# 工作台全角色中途并入、PR/CI 一键自愈与分屏/文件标签持久化设计

## 1. 背景与目标

在 Looper 工作台（Workstation）日常高频协作中，存在三类影响连续体验的断层：

1. **中途并入（Mid-Turn Steer）仅覆盖默认管家单会话**：前端在 `WorkConversation` 与 `useWorkManagerConversation` 中将 `delivery="steer"` 限制在默认 Manager 上，自定义 Manager 会话、专家管家（Fleet Manager）、任务规划者（Planner）与任务会话（Task Manager）均无法在回复进行中通过快捷键或按钮进行中途插话；当底层运行时不支持实时中途并入或开关关闭时，缺少平滑的队列置顶降级体验。同时后端在查询自定义会话 `can_steer` 能力与任务会话 `delivery="steer"` 透传上存在缺口。
2. **PR/CI 失败检查与评审意见只能逐条修复**：`WorkGitPrPanel` 目前仅支持对单个失败检查或单条未解决评审评论点击“交给智能体修复”。当一次 PR 同时存在多项 CI 失败与多条评审意见时，操作者需要重复点击并制造多轮碎片化上下文，且面板文案未接入工作台双语切换。
3. **分屏布局与打开的文件缺少跨上下文持久化**：分屏状态仅按简单 `taskId` 存储且无容量上限，不支持 `project:` / `manager:` 等多上下文键；文件浏览器每次切换任务或重启桌面端后都会丢失正在查看的文件集合与当前激活标签，且缺少可关闭的多文件标签栏。

本设计覆盖上述三个能力，不新增任何 `/api/v1/*` 操作 ID，保持向后兼容与公共仓库安全边界。

## 2. 方案设计与权衡

### 2.1 全角色中途并入与置顶排队降级

- **候选方案 A（仅前端队列置顶）**：所有非默认管家角色一律在前端排队置顶，不透传 `delivery="steer"`。优点是改动极小；缺点是浪费后端已支持实时并入的运行时能力，且任务会话服务端排队无优先级语义。
- **候选方案 B（前后端协同 + 优雅降级，推荐）**：
  - **后端能力补齐**：
    - `mid_turn_input.can_steer(agent, token=current)` 根据当前运行回合的 `TurnToken` 定位对应的 `ManagerSession`（含自定义操作者会话），避免从 HTTP 请求上下文中错误读取主会话能力。
    - `_deliver_chat` → `_deliver_task_chat` → `_accept_task_message` → `TaskManagerPool.submit(..., delivery=delivery)` 完整透传 `delivery="steer"`。
    - `TaskManagerPool.submit` 收到 `delivery="steer"` 且任务会话正在执行时：若当前常驻运行时实现 `MidTurnInput` 协议且开启中途输入，尝试实时写入当前回合（成功后通过 `WebTaskSink` 发出 `steer="merged"` 阶段事件并在主回合结束时以 ephemeral 方式结算该并入流）；若当前运行时不支持实时中途并入或写入未成功，则在服务端 `_pending` 队列中将该任务消息**置顶插入**到该任务其他普通排队请求之前，并发出 `steer="queued"` 提示。
    - `TaskManagerAgent.turn` 在回合启动前通过 `WebTaskSink.turn_started` 上报 `can_stop` 与 `can_steer`，供前端即时更新状态而无需等待轮询。
  - **前端全角色放开与优雅降级**：
    - 解除 `WorkConversation` 与 `useWorkManagerConversation` 中对 `identity.kind === "manager"` 和 `managerId === "manager"` 的硬限制，向所有 Manager（默认会话、自定义会话、Fleet 专家管家）、`PlannerWorkConversation`、`TaskWorkConversation` 统一透传 `canSteer` / `onSteer` / `onSteerUnavailable`。
    - 当 `replying === true` 且用户按下 `Ctrl/Cmd+Enter` 或点击内联按钮时：
      - `canSteer === true`：携带 `delivery: "steer"` 发起实时中途并入；若后端拒绝（如 `409 mid_turn_input_off` 或 `delivery` 字段无效），调用 `prioritizeSteerFallback` 将消息**插入 `staged` 队首（索引 `0`）**，并展示清晰双语提示。
      - `canSteer === false`：在输入框内联提供“优先插队 / Prioritize next”动作（以及 `Ctrl/Cmd+Enter` 快捷键），直接将当前草稿插入 `staged[0]`（索引 `0`），清空草稿并展示双语提示：
        - 中文：`当前运行时不支持中途插入，已置顶排队将在本轮结束后优先发送`
        - 英文：`Runtime does not support live mid-turn steer; prioritized next in queue`
    - `ChatComposer` 接入 `useWorkLocale()` 实现默认文案与附件提示双语化，同时保持未显式指定语言时与既有单测和工作台中文默认策略一致。

### 2.2 PR/CI 与评审意见一键自愈修复

- **提示词汇总器 `formatBatchPrAutofixPrompt(failingChecks, reviewComments, pr, locale?)`**：
  - 按 `name + link` 对失败检查去重，按 `id` 及内容位置指纹对未解决评审意见去重（自动过滤 `resolved === true`）。
  - 对每条 CI 失败日志尾部片段做字符上限截断（保留尾部最关键报错信息并标注截断），确保合并后的修复任务书简洁且远低于单条消息长度上限。
  - 统一输出结构化修复简报（PR 概览、失败 CI 检查列表与日志片段、未解决评审意见列表与文件行号引用、执行本地验证且不执行 force push/合入的约束）。
- **头部一键触发与双语化**：
  - 当 `failingChecks.length + unresolvedComments.length > 0` 时，在 `WorkGitPrPanel` 顶部操作栏突出渲染 **`一键自愈修复 (N)` / `Auto-Fix All (N)`** 按钮。
  - 派发策略：若任务会话当前处于回复中且可中途并入（`replying && canSteer`），优先以 `delivery: "steer"` 派发；若后端返回 `mid_turn_input_off`，自动回退为普通消息派发，确保一键自愈不中断。提供清晰的派发中、派发成功与失败反馈。
  - 使用 `useWorkLocale()` 完成 `WorkGitPrPanel` 全部可见文案与无障碍标签的中英双语化。

### 2.3 按上下文分屏布局与可关闭文件标签持久化

- **分屏布局持久化（`work-split-pane.tsx`）**：
  - 新增受限容量的 LRU 存储（`localStorage` 键 `looper.work.split.lru.v1`，最多保留 30 条记录），按规范化 `contextKey`（如 `task:<id>`、`project:<name>`、`manager:<id>`）持久化 `{ open, ratio, tab }`。
  - 保持 `readWorkSplitState` / `writeWorkSplitState` / `workSplitStorageKey` 向后兼容：裸 `taskId` 自动规范化为 `task:<id>`，读取时优先命中 LRU 并在未命中时平滑回退读取旧版单键数据；对损坏 JSON 与受限存储环境（`SecurityError` / `QuotaExceededError`）安全降级。
  - `WorkSplitPane` 新增可选 `contextKey` 属性并接入 `useWorkLocale()` 双语标签。
- **文件浏览器标签栏与持久化（`work-file-explorer.tsx`）**：
  - 在右侧文件预览/编辑区顶部增加紧凑、可关闭的**已打开文件标签栏**（支持点击切换、点击关闭按钮、中键关闭以及未保存脏状态圆点提示）。
  - 使用受限容量 LRU（`localStorage` 键 `looper.work.file_tabs.lru.v1`，最多保留 30 条记录）按上下文键（`contextKey ?? task:<taskId>`）持久化 `{ openTabs: string[], activePath: string | null }`。
  - 切换任务或重启桌面应用后自动恢复该上下文的打开标签与激活文件；待目录树加载完毕（且未截断）时自动剔除磁盘上已不存在的陈旧标签，避免对已删除文件触发无效读取请求。
  - 全部交互文案接入 `useWorkLocale()`。

## 3. 核心数据结构与接口

### 3.1 后端接口变化（无新增 V1 操作）

- `mid_turn_input.can_steer(agent: ManagerAgent, *, token: TurnToken | None = None) -> bool`
- `WebTaskSink.turn_started(*, can_stop: bool, can_steer: bool)` / `WebTaskSink.phase(label: str, *, steer: str | None = None)` / `WebTaskSink.final(text: str, outcome: str, *, ephemeral: bool = False)`
- `TaskManagerPool.submit(task_id, text, *, message_id, sink, history=(), delivery=None)`

### 3.2 前端导出接口

- `web/src/lib/steer.ts`：`prioritizeFront`、`prioritizeSteerFallback`、`steerFallbackNotice`、`isSteerRefused`
- `web/src/components/work-conversation.tsx`：`workComposerCopy(locale)`（保留 `WORK_COMPOSER_COPY`）
- `web/src/components/work-git-pr-panel.tsx`：`formatBatchPrAutofixPrompt(failingChecks, reviewComments, pr, locale?)`
- `web/src/components/work-split-pane.tsx`：`workSplitContextKey`、`readWorkSplitContextState`、`writeWorkSplitContextState`、`listPersistedWorkSplitContexts`（保留 `readWorkSplitState` / `writeWorkSplitState` / `workSplitStorageKey`）
- `web/src/components/work-file-explorer.tsx`：`PersistedFileTabsState`、`readOpenFileTabsState`、`writeOpenFileTabsState`、`listPersistedFileTabContexts`

## 4. 边界条件与异常兜底

1. **存储不可用或损坏**：所有 `localStorage` 读写包裹 `try/catch`；LRU 列表解析失败时回退空表；超过 30 条上下文时自动淘汰最久未访问条目，防止存储膨胀。
2. **并入竞态与拒绝**：前端实时 `steer` 被后端以 `409 mid_turn_input_off` 拒绝时，自动将消息置顶到 `staged[0]` 并同步把当前回合的 `canSteer` 置为 `false`，避免用户重复撞墙；若期间当前回合已结束，则回填至输入框避免静默丢消息。
3. **任务会话并发并入**：`TaskManagerPool` 限制单个运行回合最多并入 `MAX_MERGED` 条消息；写入中途若主回合恰好结束或写入返回 `False`，自动降级到服务端 `_pending` 队列置顶位置，确保至少一次送达且不丢消息。
4. **超长 CI 日志**：`formatBatchPrAutofixPrompt` 对单条日志尾部和整体简报长度设定边界，避免超出 `operator_chat.send` 32,000 字符校验上限。
5. **切换上下文清理已删除文件标签**：文件树加载完成后（且 `truncated === false`），若持久化的 `openTabs` 包含已被删除的文件，自动从标签栏移除并切换至剩余有效标签或空态，不发起多余的 `file_read` 请求。

## 5. 验证与监控

- **前端单测**：覆盖 `chat-composer.test.tsx`、`work-conversation.test.tsx`、`work-git-pr-panel.test.tsx`、`work-split-preview.test.tsx`、`work-file-explorer.test.tsx` 及 `use-work-manager-conversation.test.tsx`，验证全角色 steer、置顶降级、双语切换、批量自愈去重/截断/派发、30 条 LRU 淘汰与文件标签恢复/关闭。
- **前端构建**：执行 `npm --prefix web run build` 确保 TypeScript 严格检查与 Vite 打包零报错。
- **后端单测**：新增 `tests/test_mid_turn_steer_roles.py` 覆盖自定义 Manager 会话 `can_steer` 检测、专家管家/Planner/Task Manager `delivery="steer"` 透传、实时并入与优先级置顶队列降级，并运行 `tests/test_changelog_fragment_check.py` 与既有 steer 单测确认无回归。
