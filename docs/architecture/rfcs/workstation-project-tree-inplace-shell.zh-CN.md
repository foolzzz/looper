# RFC：工作台项目任务树与自包含原地导航壳

- 状态：实施中
- 适用范围：`web/`、`desktop/`
- 关联文档：[Workstation V3 注意力优先工作台](./workstation-v3-attention-ui.zh-CN.md)、[产品设计与界面规范](../../design.md)

## 1. 背景与目标

在 Workstation V3 将「项目」迁入 `Work 工作台` 左栏并引入顶部选项卡（`会话 | 任务 | 账本 | 定时`）之后，仍存在两类影响工作台连贯性的交互断点：

1. **项目缺少任务层级与原地预览**：点击 `Work 工作台` 左栏中的项目会直接跳离 `#work` 进入独立 `#projects/<id>` 页面，导致工作台左栏（`会话`、`项目`、`进行中`、`最近完成`）瞬间消失；操作者也无法在左栏按项目树形展开查看该项目的全部任务。
2. **工作台内部跳转容易跳出工作台壳**：点击顶部选项卡（`任务`、`账本`、`定时`）、任务顶栏的「打开任务页面」、步骤链接（`#tasks/<id>?tab=pipeline&step=...`）、待关注栏卡片或项目页内的任务/列表链接时，都会切离 `#work`，破坏工作台的持久上下文与导航锚点。

本方案的目标是将 `Work 工作台` 升级为**项目任务树 + 自包含原地导航壳（In-Place Shell）**：

- 点击工作台左栏「项目」中的任意项目，既在项目条目下方**树形展开该项目的全部任务**（按需懒加载与分页），又在工作台中间画布**原地渲染项目页（`<ProjectPage />`）**；
- 在 `Work 工作台` 内点击任意内部页面、选项卡或哈希链接（项目、项目子页签、任务、任务详情与流水线步骤、定时任务、账本、审批关卡、执行历史、系统设置），**始终留在 `#work/...` 壳内**，保持 `48px` 全局图标轨、顶部选项卡与工作台左栏稳定锚定；
- 完整保留顶层深链（`#tasks`、`#ledger`、`#schedules`、`#projects/<id>`、`#gates`、`#history`、`#settings`）的独立直达兼容，不影响外部书签与自动化链接。

## 2. 路由与状态模型设计

### 2.1 扩展 `WorkSelection`

在 `web/src/lib/work.ts` 中扩展工作台子路由状态模型：

```ts
export type WorkEmbeddedViewPage =
  | "tasks"
  | "ledger"
  | "schedules"
  | "gates"
  | "history"
  | "settings"
  | "dashboard"
  | "messages"
  | "memory"
  | "intents";

export type WorkSelection =
  | { kind: "manager"; managerId?: string; sessionId?: string }
  | { kind: "task"; taskId: string; agentId?: string }
  | { kind: "project"; projectId: string; projectSub: string }
  | { kind: "view"; page: WorkEmbeddedViewPage; sub: string; query: string };
```

### 2.2 子路径构造与解析规范

| 路由目标 | `#work/...` 子路径 | `workSelection(sub)` 解析结果 |
|------|------|------|
| 数字员工对话 | `manager` / `manager/session/<sid>` | `{ kind: "manager", ... }` |
| 任务工作区 | `task/<id>` / `task/<id>/agent/<aid>` | `{ kind: "task", taskId, agentId? }` |
| 项目页及子页签 | `project/<id>` / `project/<id>/<tail>` | `{ kind: "project", projectId, projectSub }` |
| 内嵌工作台视图 | `view/<page>[/<sub>][?<query>]` | `{ kind: "view", page, sub, query }` |

新增辅助函数：

- `workProjectSub(projectId, tail?)`：生成 `project/${encodeURIComponent(projectId)}[/${tail}]`；
- `workViewSub(page, sub?, query?)`：生成 `view/${page}[/${sub}][?${query}]`；
- `workSubFromHash(hash)`：将工作台内任意内部哈希链接映射为对应的 `#work/...` 子路径：
  - `#projects/<rest>` → `project/<rest>`
  - `#tasks/<taskId>`（无 query 且无额外斜杠的纯任务 ID）→ `task/<taskId>`
  - `#tasks` / `#tasks?<query>` / `#tasks/<subAndQuery>` → `view/tasks...`
  - `#schedules...` / `#ledger...` / `#gates...` / `#history...` / `#settings...` → `view/<page>...`
  - `#work/<rest>` → `<rest>`
  - 外部链接与非工作台顶层页面（如 `#dashboard`、`#messages`）返回 `null`，不拦截。

### 2.3 本地持久化扩展

- `workStorage.expandedProjects()` / `setExpandedProjects(ids)`：在 `localStorage["looper.work.expandedProjects"]` 中持久化工作台左栏展开的项目 ID 列表；
- `workStorage.selection()`：支持保存与恢复 `project/...` 选中态，刷新裸 `#work` 时可回到上次浏览的项目或会话。

## 3. 核心交互与组件设计

### 3.1 左栏信息层级、待确认门禁与项目任务树（`WorkList`）

工作台左栏统一采用紧凑和谐的排版尺度（分区标题 `11.5px` + 柔和计数胶囊、条目主标题 `12.5px`、次级元信息 `11px`、选中态采用柔和中性高亮 `bg-muted/85`），并以两层轻量概念分区组织模块：

- **前台协同**：`会话`（`WorkAgentSessions`）与新增的 `待确认门禁`（`WorkUserGates`，复用 `useWaitingGates()` + `fetchGates` 并监听 `looper:gates-changed`，右侧提供「查看全部门禁」入口原地打开 `#work/view/gates`，点击具体门禁原地打开对应任务）。
- **后台执行**：`项目` 任务树、`后台任务`（保留 `aria-label="进行中任务"` 兼容既有断言）与 `最近完成`。其中 `workAttention` 将无未决门禁的 `draft`/`init` 任务显式归类为 `"unstarted"`，独立折叠展示在 `未启动草稿 · N` 子组中，不再误入进行中列表；任务行通过独立于 `<a>` 的兄弟操作槽（绝不按钮嵌套链接）提供悬停/聚焦/触屏可见的「归档」（`/api/v1/tasks/done`）与「删除」（`draft` 一键直删、其余任务行内「确认 / 取消」不弹窗；活跃任务先停止再删），任务中心区顶栏与 `WorkControls` 同步提供未启动草稿与非运行中任务的清理入口。

保持 `<section aria-label="项目">`（`WorkCollapsibleSection id="projects"`）语义与项目名称结构不变，每个项目行采用「独立折叠箭头 + 项目主链接」组合：

1. **左侧折叠按钮**：`ChevronDown` / `ChevronRight`（`aria-label="展开项目任务" | "收起项目任务"`，`aria-expanded`），独立切换该项目任务树的展开与收起，不触发页面导航。
2. **项目主链接**：`href="#work/project/<id>"`、`aria-current={isCurrentProject ? "page" : undefined}`，展示 `FolderOpen` / `Folder`、项目名、沙盒豁免标记与活跃/任务计数：
   - 点击未选中的项目：自动展开该项目任务树并原地打开 `#work/project/<id>`；
   - 再次点击当前已选中的项目：在保持原地项目页的同时切换任务树折叠/展开；
   - 外部深链进入 `#work/project/<id>` 时自动展开对应项目节点。
3. **懒加载任务子树**：仅在项目展开时渲染 `role="group"`（`aria-label="<项目名> 的任务"`），调用 `fetchTasks({ projectId, limit: 50, excludeScheduled: false })` 拉取任务；当 `task_count` / `active_count` 变化时自动刷新；若存在下一页（`next_before` 非空），在树尾提供「加载更多」按钮。
4. **树内排序与行交互**：待处理（`waiting_user` / `awaiting_budget`）与进行中任务排在最前，同级按创建时间倒序；子任务行以紧凑状态点/旋转指示器 + 标题呈现，高亮当前选中的 `taskId`，点击原地打开 `#work/task/<id>`。
5. **新建项目闭环**：`ProjectDialog` 创建成功后自动展开新建项目并在工作台内原地导航至 `#work/project/<id>`。

### 3.2 工作台原地渲染与全局链接拦截（`WorkPage`）

- **项目视图（`selection.kind === "project"`）**：渲染紧凑顶栏（窄屏抽屉/宽屏左栏收起按钮 + `项目 / <项目名>` 面包屑），下方滚动容器内直接渲染 `<ProjectPage key={selection.projectId} sub={selection.projectSub} onNavigate={(next) => onNavigate("project/" + next)} />`。
- **内嵌视图（`selection.kind === "view"`）**：渲染紧凑顶栏（左栏收起按钮 + 视图标题；当视图为具体任务详情 `view/tasks/<taskId>` 时额外提供一键「← 返回任务对话」按钮回到 `#work/task/<taskId>`），下方滚动容器内按 `selection.page` 渲染 `<TasksPage />`、`<LedgerPage />`、`<SchedulesPage />`、`<GatesPage />`、`<AgentHistoryPage />` 或 `<SettingsPage />`，并将其 `onNavigate` / `onQuery` 回调全部留在 `#work/view/...`。
- **任务顶栏「打开任务页面」**：保留 `href="#tasks/<taskId>"` 语义属性，点击时通过原地回调路由到 `#work/view/tasks/<taskId>`，直接展开完整任务详情而不脱离工作台。
- **捕获阶段哈希链接拦截器（`onClickCapture`）**：挂载于 `WorkPage` 根容器，拦截工作台主画布与辅助栏中任意普通左键点击的 `<a href="#...">`，经 `workSubFromHash(href)` 映射后调用 `event.preventDefault()` 与 `onNavigate(mapped)`；同时跳过左栏自有导航与显式自处理链接，避免重复触发，并兼容子组件中的 `stopPropagation()`（如计划任务徽标、失败检查跳转等）。

### 3.3 顶部全工作台选项卡、命令面板原地切换与全局侧栏瘦身（`App.tsx` / `Sidebar`）

- `<WorkTopTabs>` 收敛全部工作台家族视图选项卡：`会话`、`概览`、`任务`、`账本`（启用或激活时）、`定时`、`消息流`、`记忆`、`意图`（启用或激活时），容器使用 `min-w-0 max-w-full overflow-x-auto overscroll-x-contain whitespace-nowrap` 防止 `375px` 移动端视口发生横向溢出；同时结合 `route.page` 与 `route.sub` 计算激活态。
- 全局 `Sidebar` 的主导航仅保留 `Work 工作台`（`WORK_FAMILY_PAGES` 覆盖 `work / dashboard / tasks / ledger / gates / schedules / messages / memory / intents`），保留顶部 `⌘K` 搜索、`GlobalAttentionPill` 及底部 `Settings`、外观切换与退出入口。
- 当用户已在 `Work 工作台`（`route.page === "work"`）点击顶部选项卡或通过命令面板（`⌘K`）/ `⌘,` 切换页面与设置时，一律原地路由至 `#work/manager` 或 `#work/view/<page>`，`WorkList` 不会卸载重建；
- 当用户通过外部深链直接位于 `#dashboard`、`#tasks`、`#ledger`、`#schedules`、`#messages`、`#memory`、`#intents` 等顶层路径时，原有直达路由与切换行为保持完全兼容。

### 3.4 左栏稳态保护与防误触收起

- **最小宽度保护**：`fitWorkColumns` 在 `leftOpen` 为真时始终保留 `WORK_LEFT_COLUMN.min`（`16rem`），避免在右侧详情关闭（`rightOpen === false`）且视口紧凑或打开待关注栏时将左栏挤压至近零宽度。
- **降低分屏抽屉断点**：将 `LIST_IN_FLOW` 从 `(min-width: 800px)` 调整为 `(min-width: 640px)`，避免桌面半屏浏览时过早将左栏藏入抽屉。
- **防误触按钮归位**：将 `aria-label="收起左栏"`（`PanelLeftClose`）按钮移至 `WorkList` 左栏自有轻量顶栏右上角；中心区顶栏在左栏展开态不再紧邻标题渲染收起按钮，仅在左栏已收起或 `< 640px` 抽屉模式下显示 `aria-label="展开左栏"` / `"打开任务列表"`，保留 `looper.work.leftCollapsed` 持久化与 `⌘\` 快捷键。

### 3.5 Web 与桌面端柔和低眩光默认主题统一

- **默认主题收敛为 `"light"`**：`web/index.html`、`web/src/lib/theme.ts`、`desktop/src/main/main.ts` 及 `desktop/src/shell/{shell,pair,quick-ask,offline}.html` 在未显式配置偏好时统一回退暖纸浅色（`"light"`）。
- **低眩光柔和色板**：浅色主题采用暖纸壳 `#f1f0ec` + 暖象牙主画布 `#f9f8f5` + 卡片 `#f3f2ee` + 柔墨文字 `#222226`；深色主题采用柔和石墨壳 `#151518` + 主画布 `#19191d` + 卡片 `#1e1e23` + 柔白文字 `#e8e8ed`，桌面壳窗口与网页工作区颜色完全无缝衔接。

## 4. 边界与异常兜底

- **存储不可用**：`localStorage["looper.work.expandedProjects"]` 读写失败或内容损坏时安全回退为空数组，不影响展开/折叠交互。
- **任务树请求失败与竞态**：项目任务树使用请求代次与卸载标记隔离过期响应；请求失败时在树内就地展示错误信息与「重试」按钮，不阻塞工作台其他区域。
- **子路径带查询参数**：针对 `TasksPage` 内部从 `sub.split("?")` 读取任务详情查询参数（如 `t-1?tab=pipeline&step=w1`）而从 `query` 读取列表筛选参数（如 `project=p1`）的既有约定，`WorkPage` 精确区分有/无 `selection.sub` 的传参方式，确保步骤高亮与项目筛选均正常工作。
- **修饰键与新标签页**：拦截器仅处理普通左键点击（`isPlainClick`），`⌘/Ctrl/Shift/Alt` 点击或中键点击保留浏览器原生行为。

## 5. 验收与验证

1. **单元测试**：覆盖 `WorkList` 项目任务树展开/折叠/懒加载/持久化/子任务打开、`WorkPage` 原地项目页与内嵌视图渲染、捕获拦截器（含 `#projects/<id>`、`#tasks/<id>`、`#tasks?project=<id>`、`#tasks/<id>?tab=pipeline&step=w1`、`#schedules`、`#ledger`、「打开任务页面」与「← 返回任务对话」），以及 `App` 顶部选项卡原地切换与顶层深链兼容。
2. **全量前端测试与构建**：`npm --prefix web test -- --run` 与 `npm --prefix web run build` 全部通过。
3. **无头浏览器实测**：在 `1440×900` 浅色模式下打开 `#work/project/<id>`，确认左栏项目任务树展开、中间画布完整呈现项目页、`48px` 图标轨与顶部选项卡稳态停留且无布局错位。
