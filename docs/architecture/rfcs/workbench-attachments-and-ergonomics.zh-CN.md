# Workbench 多模态任务附件与人因交互升级（ERD）

- 状态：设计定稿并实施
- 范围：`web/src/lib/api-task-attachments.ts` 与工作台组件层（`work-file-explorer.tsx`、`work-conversation.tsx`、`work-split-pane.tsx`、`chat-composer.tsx`、`work-account-switcher.tsx`、`work-status-bar.tsx`）
- 边界声明：本方案仅涉及前端工作台组件层与独立 API 封装，不修改 `looper/**`、`desktop/**`、`web/src/App.tsx`、`web/src/pages/work.tsx` 及 `web/src/lib/work.ts`

---

## 1. 背景与目标

Looper 工作台已具备双栏分屏检查器、工作区文件浏览器、消息排队/中途并入（steer）以及多账号 OAuth 凭证池能力，但日常高频使用中仍有三类明显体验缺口：

1. **任务多模态附件尚未接入界面**：后端已提供受限目录 `.looper-attachments/` 的 `tasks.attachments_list`、`tasks.attachment_upload`、`tasks.attachment_delete` 接口，但前端文件浏览器与任务对话输入区尚未打通上传、缩略图预览、下载与删除闭环。
2. **宽屏分屏与排队消息编辑不够顺手**：
   - 宽屏（`>= 1280px`）用户常希望同时对照「对话 + 文件 + 代码改动（或预览）」，当前 `WorkSplitPane` 仅支持 2 栏；
   - `ChatComposer` 暂存区当前只能一次性把全部排队消息拉回输入框或直接删除，缺少对单条排队消息的精准「撤回编辑」操作。
3. **自动轮转账号缺少轻量态感知**：当多账号池因冷却或优先级自动轮转到备用账号时，输入框切换器仅显示「自动轮转」，状态栏仅展示整体配额百分比，缺少低干扰的当前生效/已轮转账号胶囊与悬浮详情。

---

## 2. 方案设计

### 2.1 W10-1：任务多模态附件 UI

#### 2.1.1 API 客户端封装（`web/src/lib/api-task-attachments.ts`）

直接对接 `looper/agents/v1_domains/task_attachments.py` 定义的三个 V1 操作：

| 操作 ID | 路径 | 请求体 | 返回结构 |
| --- | --- | --- | --- |
| `tasks.attachments_list` | `POST /api/v1/tasks/attachments_list` | `{ task_id }` | `{ task_id, kind: "ok" \| "unavailable", directory, attachments: TaskAttachmentRecord[], reason: "workspace_missing" \| null }` |
| `tasks.attachment_upload` | `POST /api/v1/tasks/attachment_upload` | `{ task_id, filename, content_base64, mime_type? }` | `{ task_id, attachment: TaskAttachmentRecord }` |
| `tasks.attachment_delete` | `POST /api/v1/tasks/attachment_delete` | `{ task_id, attachment_id }` | `{ task_id, attachment_id, deleted: boolean }` |

核心辅助能力：
- 体积与数量前置校验：单文件不超过 `10 MiB`（`TASK_ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024`），单任务最多 `100` 个附件，超限时提前给出清晰的中英文提示并避免发送无效请求。
- 本地会话缓存与跨组件同步：
  - 模块内维护轻量内存缓存（按 `taskId:attachmentId` 缓存本次上传或已读取的 `data:` URL / 文本内容），使新上传图片无需额外往返即可立即展示缩略图与下载；
  - 通过 `window` 自定义事件 `looper:task-attachments-changed`（`notifyTaskAttachmentsChanged` / `subscribeTaskAttachmentsChanged`）实现 `WorkConversation` 与 `WorkFileExplorer` 之间的零耦合自动刷新。
- 预览与下载复用现有受限读接口 `fetchTaskFileRead(taskId, record.relative_path, 1_048_576)`：
  - 图片附件返回 `data:image/...;base64,...`，直接用于缩略图展示与 Blob 下载；
  - 文本/日志/Markdown 附件返回 UTF-8 内容，支持直接预览与下载；
  - 若文件为大体积二进制且无本地缓存，清晰提示在工作区相对路径查看（不静默吞错）。

#### 2.1.2 文件浏览器集成（`web/src/components/work-file-explorer.tsx`）

- 顶部工具栏新增「上传附件 / Upload」按钮与隐藏 `<input type="file" multiple>`，同时支持将文件拖放到附件区或聚焦时 `Cmd/Ctrl+V` 粘贴截图直接上传。
- 左侧树栏内置可折叠/常驻的「任务附件 / Task Attachments」分区（`data-task-attachments-section`）：
  - 展示附件计数、每个附件的缩略图（图片）或类型图标、文件名、格式化体积（`formatBytes`）与类型标签（如 `PNG`、`PDF`、`LOG`）；
  - 行内操作：点击预览（直接在右侧多标签页打开 `record.relative_path`）、下载（触发浏览器下载）、引用到对话（`@.looper-attachments/...`，当提供 `onReferencePath` 时）、删除（调用 `deleteTaskAttachment` 并同步关闭对应打开标签、刷新树）。
- 兼容与降级：当服务端返回不支持（`isMissingOperation`）或兼容层空对象 `{}` 时静默降级，不影响原有文件树浏览与编辑。

#### 2.1.3 任务对话集成（`web/src/components/work-conversation.tsx`）

- 仅当 `identity.kind === "task" || identity.kind === "planner"` 时启用任务附件条（Manager 对话维持原有内联消息附件机制不变）。
- 在 `ChatComposer` 接入可选 `onUploadFiles?: (files: File[]) => void | Promise<void>` 回调：任务对话通过该回调复用文件选择器 `+`、剪贴板粘贴图片与拖放上传，将文件直接物化至任务工作区 `.looper-attachments/`。
- 在输入框上方展示紧凑的「任务附件」胶囊条（`data-work-task-attachments`）：
  - 展示图片微缩图 / 文件图标、文件名、体积、类型；
  - 支持点击插入 `@relative_path` 引用到输入框、预览/下载（弹窗或内联大图预览）、删除，以及清晰的上传中/错误提示（中英文双语）。
- 初始加载遇到不支持的旧服务或网络不可达时静默隐藏，不产生干扰告警。

---

### 2.2 W10-2：宽屏三栏分屏预设与排队消息撤回编辑

#### 2.2.1 宽屏三栏分屏（`web/src/components/work-split-pane.tsx`）

- 在分屏检查器顶栏新增布局预设切换组（`data-split-layout-presets`）：
  - **单栏（`1`）**：调用 `handleClose()` 收起分屏回到专注对话视图；
  - **双栏（`2`）**：经典「对话 + 检查器」双栏布局（默认）；
  - **三栏（`3`）**：宽屏预设「对话 + 主检查器 + 副检查器」（如 `对话 | 文件 | 代码改动` 或 `对话 | 文件 | 实时预览`）。
- 视口与滚动锁约束：
  - 外层与三栏容器统一使用 `min-h-0 min-w-0 overflow-hidden`，避免任何子面板撑破视口或产生横向滚动；
  - 第三栏使用响应式类 `hidden xl:flex`（`>= 1280px` 展开，窄屏自动折叠并保持主副两栏可用），同时提供独立的可拖拽/键盘调节分隔条（`data-work-split-separator="secondary"`）与独立的标签切换器及关闭第三栏按钮。
- `localStorage` 持久化与向后兼容：
  - 扩展 `PersistedWorkSplitState` 增加可选字段 `columns?: 2 | 3`、`secondaryTab?: WorkSplitInspectorTab`、`secondaryRatio?: number`；
  - **严格兼容约定**：当处于默认 2 栏状态时，序列化与读取返回 `{ open, ratio, tab }`（不附加冗余默认键），确保既有持久化格式与读取断言完全兼容；切换至 3 栏时按同一 30 条有界 LRU 持久化并在重挂载后精确恢复。

#### 2.2.2 排队消息单条撤回编辑（`web/src/components/chat-composer.tsx`）

- 保留顶部「编辑 / Edit」按钮（一次性拉回全部排队消息，兼容原有快捷键 `↑` 与触控流程）。
- 为暂存列表中每条排队消息 `<li>` 新增独立的「撤回编辑 / Recall to edit」按钮（`data-recall-queued-item={index}`）：
  - 点击后仅将该条消息从 `staged` 中移除，其余排队消息保持原顺序不变；
  - 通过 `pullBack([item], draft)` 将该条内容无损合并到当前输入框（若输入框为空则直接填入，若已有未发送草稿则保留原草稿并以空行拼接，绝不丢失文字）；
  - 自动重置历史翻看状态、将光标定位到末尾并聚焦 `textarea`，方便立即修改重发。
- `ComposerCopy` 增加可选 `recallItem?: string` 文案键，内置完整中英文默认文案。

---

### 2.3 W10-3：轻量账号轮转胶囊

涉及 `web/src/components/work-account-switcher.tsx` 与 `web/src/components/work-status-bar.tsx`：

- 统一的纯函数轮转状态推导（`resolvePoolRotationState` / `summarizeRuntimePools` 扩展）：
  - 按 `priority` 升序 + `label` 排序确定主账号（`primaryAccount`）；
  - 结合 `pinnedAccountId`、`last_used_at`、`status` 与 `cooldowns` 识别当前生效账号（`activeAccount`）及是否发生轮转（`rotated`：多账号池中生效账号非主账号，或主账号处于冷却/暂停/登出状态而由备用账号承接，或会话内检测到活跃账号切换）。
- **无打扰视觉呈现**（严禁刺眼横幅或弹窗）：
  - `WorkAccountSwitcher`：在自动轮转或固定使用池内账号时，于触发胶囊内/旁呈现紧凑的微胶囊（`data-account-rotation-pill`），显示简短账号标签与微图标；发生轮转时采用低饱和暖色微描边并带 `title` 悬浮详情（说明当前生效账号、主账号状态与池内可用数），支持中英文双语；
  - `WorkStatusBar`：在左侧配额区为正在使用池内账号或已发生自动轮转的运行时提供低干扰微胶囊（`data-account-rotation-pill={runtime}`），展示紧凑账号名，鼠标悬浮 `title` 展示轮转链路（如 `主力账号 A（冷却中）→ 备用账号 B`），点击直接展开既有配额详情弹层。

---

## 3. 边界与异常兜底

1. **受限 `localStorage`**：所有分屏三栏状态读写包裹 `try/catch`，隐私模式或配额满时不抛异常，当前会话仍可自由切换。
2. **大文件与并发操作**：上传超过 `10 MiB`、空文件或超过 `100` 个附件时在客户端/服务端清晰拦截并给出可关闭告警；请求支持 `AbortSignal`，任务切换时取消过期请求避免竞态覆盖。
3. **旧版服务端兼容**：当后端尚未提供 `tasks.attachments_*` 接口（404/405/501）时，附件模块静默退化，不影响文件浏览器和对话发送。
4. **可访问性与动效**：所有新增按钮具备语义化 `aria-label`、`title`、键盘可达焦点环及 `pointer-coarse:` 触控尺寸；过渡动画遵循 `motion-reduce:transition-none`。

---

## 4. 验收与测试计划

- `web/src/lib/api-task-attachments.test.ts`：覆盖列表、上传、删除 V1 请求契约、大小校验、事件广播与降级处理。
- `web/src/components/work-file-explorer.test.tsx`：补充附件列表、缩略图、上传（文件选择/拖放）、预览打开标签、下载与删除测试，验证既有文件树与乐观锁编辑测试全绿。
- `web/src/components/work-conversation.test.tsx`：补充任务对话附件上传、剪贴板粘贴、引用 `@path`、删除及中英文文案测试。
- `web/src/components/work-split-pane`（`work-split-preview.test.tsx`）：补充 3 栏预设切换、副检查器标签切换、`localStorage` 持久化与恢复、2 栏兼容格式、窄屏/溢出类断言。
- `web/src/components/chat-composer.test.tsx`：补充单条排队消息撤回编辑（保留其余排队项 + 无损合并现有草稿 + 聚焦输入框）。
- `web/src/components/work-account-switcher.test.tsx` & `web/src/components/work-status-bar.test.tsx`：补充池内账号与自动轮转微胶囊渲染、悬浮详情、无打扰样式与双语测试。
- 全量门禁：`npm --prefix web test`、`npm --prefix web run build`、`uv run --extra test python -m pytest tests/test_web_source_boundary.py`。
