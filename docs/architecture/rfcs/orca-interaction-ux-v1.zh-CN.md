# Looper 桌面与工作台交互升级方案（UX-1 ~ UX-4）

- **状态**：已确认，按阶段连续落地
- **适用范围**：`web/` 工作台、`looper/agents/v1_domains/` 只读 Diff 接口、`desktop/`（`Looper.app` 桌面端渐进增强）
- **前置基础**：`Looper Desktop`（`Looper.app` 桌面壳）与柔和浅色 / 柔深色 / 自动双主题视觉体系已落地

---

## 1. 背景与目标

Looper 在后台具备多数字员工（Fleet Managers）、多会话隔离（`operator_sessions` + `chat_messages` 跨渠道会话）、任务编排（Planner / Worker / Reviewer）以及本地 worktree 执行能力，但在交互层仍有四类明显体验短板：

1. **智能体与会话不可见、难切换**：工作台左侧仅固定展示单个默认 `"管家"` 入口，无法直接浏览舰队中的所有数字员工（Fleet Managers）、查看或切换单个智能体名下的多个会话（网页会话、命名隔离会话、飞书 / Telegram 渠道会话），也难以直接切换到任务内的 Planner / Worker / Reviewer 会话查看聊天记录并立即输入补充指令。
2. **输入与上下文装配效率偏低**：对话输入栏缺少就地模型/Profile 切换胶囊、`⌘V` 粘贴截图/拖放附件、`/` 斜杠指令面板、`@` 提及补全以及划词 `"引用追问"`。
3. **代码审查与返工割裂**：工作台任务视图仅有改动文件清单，缺少内置 Unified/Split Diff 预览与行级评审意见回传智能体的闭环。
4. **过程展示与本地终端协同不足**：工具调用与探索日志仍偏原始，等待人工审批的 User Gate 卡片缺少键盘直达操作，桌面端 `Looper.app` 尚未内置一键唤起的 worktree 终端抽屉（`⌘J`）。

本方案分四个独立可交付、可独立回滚的阶段（`UX-1` ~ `UX-4`）系统补齐上述交互体验。

---

## 2. 总体架构与核心路由

### 2.1 工作台统一路由（`#work/...`）

| 路由 | 语义 | 中央窗口视图 | 底部输入框能力 |
| --- | --- | --- | --- |
| `#work` | 恢复上次选中项（默认 `#work/manager`） | 同目标项 | 同目标项 |
| `#work/manager` | 默认管家（`manager`）最近活跃会话 | 会话聊天记录 + 实时流式回复 | 发送 / 排队 / 中途并入（steer） / 停止 |
| `#work/manager/<managerId>` | 指定数字员工最近活跃会话 | 该智能体会话聊天记录 | 向该数字员工发送 / 排队 / 停止 |
| `#work/manager/<managerId>/session/<sessionId>` | 指定数字员工的指定会话 | 该会话完整聊天记录（含加载更早对话） | 直接向该会话输入内容并接收流式回复（归档会话可一键恢复后发送） |
| `#work/task/<taskId>` | 指定任务的规划者 / 任务管家对话与执行流 | 对话与工具活动流 / 代码改动 Diff（UX-3） | 向运行中的规划者 / 任务管家发送补充消息 |
| `#work/task/<taskId>/agent/<agentId>` | 指定任务步骤的 Worker / Reviewer 执行会话 | 该子智能体的完整对话与工具记录 | 底部提供向该任务规划者发送带上下文补充指令的输入框 |

### 2.2 前端与服务端接口契约

所有 `UX-1` 与 `UX-2` 所需核心能力均复用现有 v1 Operator API，无需破坏性变更：

- 智能体发现：`POST /api/v1/managers/list` + `POST /api/v1/operator_chat/targets`
- 会话清单与生命周期：`POST /api/v1/operator_chat/sessions`（支持 `manager` 参数）+ `POST /api/v1/manager_sessions/{list,create,rename,archive,restore}`
- 会话历史与流式交互：`POST /api/v1/operator_chat/messages`（支持 `manager`、`before` 游标分页）、`POST /api/v1/operator_chat/send`（支持 `target: { kind: "manager", id }`、`attachments`）、`POST /api/v1/operator_chat/turn`、`POST /api/v1/operator_chat/thread_events`
- 会话级 Profile 切换：`POST /api/v1/manager_session/{get,select_profile}`
- 任务代码改动 Diff（`UX-3` 新增）：`POST /api/v1/tasks/diff`（只读 `ActionLevel.MACHINE`，复用 `looper/agents/task_changes.py` 的仓库与分支校验边界，返回有界大小的结构化文件补丁）
- 桌面端本地终端（`UX-4` 渐进增强）：`window.looperDesktop.terminal` IPC（仅在 `Looper.app` 连接本机服务且目标目录通过路径校验时启用，基于无原生 ABI 依赖的 PTY 桥接进程）

---

## 3. 分阶段交付设计

### 阶段 `UX-1`：智能体与会话侧栏 + 中央多会话聊天窗口 + 空间减噪 + 全局 `⌘K` 命令面板

1. **左侧「智能体与会话」导航器（`web/src/components/work-agent-sessions.tsx`）**：
   - 在工作台左栏顶部展示全部可用数字员工（默认 `管家` 及其他已启用 Managers，如领域专项管家），支持一键切换当前智能体。
   - 展开/选中任意智能体时，展示其名下的 **会话记录列表**：合并命名隔离会话（`operator_sessions`）与跨渠道历史线程（网页 / 飞书 / Telegram / API），每条显示会话标题或摘要、来源渠道标识、消息条数与最近活跃时间。
   - 提供 **`+ 新建会话`** 按钮：默认管家优先调用 `manager_sessions.create` 创建独立上下文会话（失败或达到上限时平滑回退到本地新线程 ID），其他管家自动生成独立线程 ID 并立即跳转、聚焦输入框。
   - 点击任意会话即在中央聊天窗口打开该会话的完整历史记录，并可直接在底部输入框继续输入与发送；如会话处于 `archived` 状态，提供一键 **`恢复会话`** 操作。
2. **多管家多会话状态与历史分页（`web/src/lib/use-work-manager-conversation.ts`）**：
   - 取消对单一 `"manager"` 与单一 `localStorage` 指针的硬编码，按 `managerId` 维护各自会话指针，支持显式传入 `sessionId`、跨会话无缝切换、安全取消旧流与防脏写、`ForeignConversationError` 隔离保护，以及长会话顶部 `"加载更早对话"` 分页加载。
   - `delivery: "steer"` 严格遵循服务端边界，仅对默认管家开放；其余管家均完整支持发送、排队与停止。
3. **任务子智能体会话切换（`web/src/pages/work.tsx` + `web/src/components/work-agent-transcript.tsx`）**：
   - 任务视图顶栏在存在步骤子智能体（Worker / Reviewer）时展示会话切换胶囊（`规划者会话` | `步骤 N · 执行者` | `步骤 N · 评审者`），点击后可在中央窗口直接查看该子智能体的执行对话记录，并可通过底部快捷输入将针对该步骤的指令发送给任务规划者。
4. **空间减噪与全局 `⌘K` 命令面板（`web/src/components/command-palette.tsx`）**：
   - 主侧栏增加显式 `搜索 / 跳转… ⌘K` 触发入口与全局 `⌘,` 设置快捷键；管家视图右侧 `待关注` 栏支持一键收起/展开，把最大屏幕面积留给中央聊天窗口。
   - `⌘K` 面板支持跨页面实时检索并一键跳转：全部数字员工、最近会话、进行中与服务端检索任务（`tasks.select`）、主题切换（浅色 / 深色 / 自动）以及各页面与设置子页。

### 阶段 `UX-2`：富输入框、就地模型切换、粘贴附件与划词引用

- 输入框底栏集成 **Model / Profile 切换胶囊**（读写当前会话的 `manager_session` / 任务管家 Profile）。
- 支持 `⌘V` 粘贴剪贴板截图、拖放文件与附件选择按钮，展示缩略图与大小，直连 `operator_chat.send` 的 `attachments` 字段。
- 输入 `/` 唤起斜杠命令浮层（`/new`、`/status`、`/stop` 等），输入 `@` 唤起项目 / 任务 / 改动文件补全浮层。
- 在聊天记录区划选文本时浮现 **`引用追问`** 按钮，一键将选中段落以 Markdown 引用格式插入输入框并聚焦。

### 阶段 `UX-3`：内置交互式 Diff 查看器与行级评审意见回传

- 后端新增只读接口 `POST /api/v1/tasks/diff`，严格复用 `task_changes.py` 的路径和分支校验边界，返回单文件或全任务有界 Unified Diff（含增删行统计、二进制与截断标记）。
- 任务中央工作区顶栏提供 **`对话` | `代码改动`** 切换标签；内置文件树与 **Unified / Split** 视图切换。
- 支持点击任意代码行号添加行级评审意见，汇总多文件多行草稿后一键 **`发送给智能体修改`**，格式化为结构化文件路径+行号+上下文发往当前任务对话流并切回对话观察执行。

### 阶段 `UX-4`：语义化工具卡片、键盘优先审批卡与 `Looper.app` 内置终端抽屉

- 优化活动流工具调用展示：文件编辑折叠为 `路径 +N -M`（可点击直跳 Diff），命令执行附带紧凑输出预览，连续只读探索自动分组折叠。
- 等待人工回答的 User Gate 卡片支持快捷键直选（数字键选选项、`⌘Enter` 提交），保持原有无障碍与按钮语义完整。
- `Looper.app` 桌面端通过预加载桥接暴露 `terminal` IPC（Python `pty` 子进程驱动用户登录 Shell，严格校验本地 task worktree 路径），工作台任务顶栏渐进展示 **`终端 ⌘J`** 按钮与可拖拽高度的底部终端抽屉。

---

## 4. 边界、异常兜底与安全要求

- **权限与归属隔离**：切换不同数字员工会话时始终传入 `manager` 参数并校验归属，防止跨管家串线或泄露未确认缓存消息。
- **兼容性与渐进降级**：旧版服务端未提供 `manager_sessions.*` 或 `tasks.diff` 时，前端静默降级为普通线程创建或纯文件列表，不阻塞既有工作流；普通浏览器不展示桌面端专属的本地终端与编辑器入口。
- **大响应保护**：`tasks.diff` 单次返回限制最大字节数与文件数，遇到二进制文件或超限补丁明确标注 `binary` / `truncated`，不拖垮浏览器渲染。
- **公私边界**：所有文档、界面文案、测试夹具均不包含本机绝对路径或内部环境信息。

---

## 5. 验收与测试策略

- **单元测试**：
  - `web/`：覆盖 `work-agent-sessions`、多管家多会话 `useWorkManagerConversation`、`CommandPalette`、富输入框附件/补全/引用、`WorkDiffViewer` 行级评论合成、工具卡片与终端抽屉组件，确保全量 Vitest 与 Vite 生产构建 100% 通过。
  - `looper/`：`UX-3` 新增 `tests/test_task_diff.py` 覆盖 task branch、working tree、二进制文件、路径越界拒绝与截断边界，并通过 `test_tool_levels.py` 与 API 契约检查。
  - `desktop/`：`UX-4` 新增终端会话管理与路径校验单测，通过 `npm --prefix desktop test` 与 macOS arm64 打包。
- **实机验证**：升级本机服务并重建 `/Applications/Looper.app`，在真实服务上运行 `--smoke-test` 与 `--capture-screenshots`，检查深浅双主题下的智能体侧栏、会话切换、聊天记录与输入框渲染效果。
