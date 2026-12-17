# RFC / ERD: Looper iOS 前台秘书与后台数字员工协同升级（Option A）

- **状态**: 实施中（Tier L2）
- **范围**: `mobile/ios/LooperKit`、`mobile/ios/LooperApp`（零后端破坏性改动，复用现有 `/api/v1/*` 与 `/api/mobile/*` 接口）
- **相关文档**: `docs/architecture/agent-system.md`、`docs/design.md`、`mobile/ios/README.md`

---

## 1. 背景与目标

Web 与 Desktop 工作台已全面切换为「**前台秘书统一接待（`routing_mode == "global"`） + 后台数字员工（领域负责人，`routing_mode == "explicit_only"`）协同执行**」模式，而 `mobile/ios/` 仍停留在旧版扁平多 `Manager` 形态：

1. Tab 1 导航、空状态及默认标题仍使用扁平 `"Manager"` / `"Default Manager"` 心智，未区分前台秘书与后台数字员工；
2. `ManagerInfo` 未解码服务端 `archived: Bool`，切换面板把所有 Manager 扁平混排，未折叠已归档/停用员工，且切换到后台数字员工时静默隐藏新建会话框而无说明；
3. 对话气泡仅渲染纯 Markdown，未解析前台秘书消息末尾的委派回执（`⚡ 已转交 ...（协作单 #...）`）与任务创建回执块，也未接入 `POST /api/v1/employee_collab/list` 实时状态查询与一键跳转；
4. Tab 2 `WorkbenchView` 仅消费 `/api/mobile/bootstrap` 的 `active_tasks`（只含活跃态任务），缺少近期已完成/已停止任务、后台数字员工在岗状态条、按项目（Project）分组视图及左滑归档能力；
5. iOS 界面中英文文案硬编码混排，缺少统一的 `zh` / `en` 双语切换。

**本次目标（方案 A）**：在不修改服务端现有路由契约的前提下，将 iOS 客户端完整对齐 Web/Desktop 的前后台协同架构与双语体验。

---

## 2. 服务端接口契约核验

所有目标端点均已在服务端注册，且在 `looper/agents/mobile_auth.py` 中对已配对移动设备放行（`read_only` 设备仅限读接口，写操作在客户端根据 `scope.allowsWrites` 禁用并由服务端兜底返回 `403 device_read_only`）：

| 用途 | 路由 | 权限 | 关键字段与客户端消费方式 |
|---|---|---|---|
| 快速引导快照 | `GET /api/mobile/bootstrap` | 读 | `active_tasks`、`pending_gates`、`pending_client_requests`、`managers`、`routing_mode` |
| 数字员工列表 | `POST /api/v1/managers/list` | 读 | `managers[]`：`id`、`name`、`description`、`enabled`、`archived`、`builtin`、`routing_mode`、`state.busy`、`spend` |
| 员工间委派协作单 | `POST /api/v1/employee_collab/list` | 读 | 入参 `{manager_id?, collab_kind?, limit?}`；返回 `requests[]`：`collab_id`、`from_manager_id`、`to_manager_id`、`collab_kind`、`subject`、`payload.task_ids`、`state`、`response_text` |
| 工作台全量任务页 | `POST /api/v1/tasks/page` | 读 | 入参 `{limit, manager_id?, project_id?}`；返回 `tasks[]`（含 `completed`/`stopped`/`failed`/`cancelled`/`draft` 及 `project_id`、`project_name`、`manager_id`、`manager_name`、`cost`）、`counts`、`next_before` |
| 已归档任务清单 | `POST /api/v1/tasks/archived_list` | 读 | 入参 `{}`；返回 `items[]`（`task_id`、`archived_at`）用于客户端过滤工作台视图 |
| 任务归档 / 取消归档 | `POST /api/v1/tasks/archive` / `unarchive` | 写 | 入参 `{task_id}`；允许非活跃状态 `stopped`/`draft`/`init`/`failed`/`cancelled`/`completed`，活跃任务返回 `409` |

---

## 3. `LooperKit` 协议与状态设计

### 3.1 统一双语偏好与 Simulator 确定性参数
- 新增 `LooperLanguagePreference`（`system` / `zh` / `en`）与 `WorkbenchGroupingMode`（`status` / `project`），持久化在 `UserDefaults`（`looper.ios.language_preference`）。
- `LooperStore` 提供 `effectiveLanguageCode`、`isChineseLocale`、`tx(_ zh:, _ en:)`，并将发送消息与 steer 的默认语言与当前偏好对齐。
- `SimulatorLaunchConfig`（仅 `#if targetEnvironment(simulator)` 生效）新增 `--looper-sim-locale zh|en`、`--looper-sim-open-switcher`、`--looper-sim-workbench-grouping status|project`，用于自动化确定性视觉验收。

### 3.2 前后台角色语义与 `archived` 解码
- `ManagerInfo` 新增 `archived: Bool`（缺省解码为 `false`，向下兼容旧版服务端与已有单测）；新增计算属性：
  - `isFrontDeskSecretary`: `id == "manager" || routingMode == "global"`
  - `isBackOfficeEmployee`: `!isFrontDeskSecretary`
  - `isActiveForSelection`: `enabled && !archived`
- `LooperStore` 提供分区视图：`frontDeskManagers`、`activeBackOfficeEmployees`、`archivedOrDisabledEmployees`、`isCurrentTargetFrontDeskSecretary`、`activeManagerDisplayName`、`activeRoleBadgeText`、`activeTaskCount(forManagerId:)`。

### 3.3 委派回执解析器（`DelegationReceiptParser`）
与 Web `web/src/components/work-delegation-capsule.tsx` 保持语法一致，将助手消息尾部机器生成的回执段从自然语言正文分离为：
- `DelegationReceiptCapsule`：匹配 `⚡ 已转交 <TargetName>（<manager-id>）跟进：<subject>（协作单 #<collabId>）`（兼容中英文括号），供前端渲染折叠胶囊；
- `TaskReceiptCapsule`：匹配 `任务已创建并启动：` / `任务已创建，还没有开始：` 及其列表字段与任务 ID，支持一键跳转工作台对应任务。

### 3.4 工作台全量任务聚合与乐观归档
- `TaskSummary` 补充 `projectId: String?` 与 `isArchivable`（`stopped` / `draft` / `init` / `failed` / `cancelled` / `completed` 且无 `hasCostHold`）。
- `LooperClientProtocol` 扩展 5 个方法（提供默认协议扩展以保持既有单测桩零破坏）：`fetchTasksPage`、`archiveTask`、`unarchiveTask`、`listArchivedTasks`、`listEmployeeCollabRequests`。
- `LooperStore.refreshWorkbenchData()` 并发拉取 `managers`、`tasks/page`、`tasks/archived_list`、`employee_collab/list`，将 `snapshot.activeTasks` 与 `tasks/page` 按 `taskId` 去重合并并剔除 `archivedTaskIds` 存入 `workbenchTasks`；bootstrap 成功后自动触发，确保活跃与近期已结束任务均实时可见。
- `archiveWorkbenchTask(_ taskId:)` 采用乐观更新（立即移出列表并加入 `archivedTaskIds`），若接口报错（如 `409 task_active` 或 `403 device_read_only`）则完整回滚并展示可关闭错误提示。

---

## 4. `LooperApp` UI 与交互设计

### 4.1 顶层导航（L1）
- 四大 Tab 与 iPad 侧栏全面双语化：`秘书 / Secretary`、`工作台 / Workbench`（角标显示活跃/待关注任务数）、`待你处理 / Needs You`、`服务器 / Servers`。

### 4.2 Tab 1：前台秘书对话与分区切换器
- **顶栏身份识别**：展示服务器名称、当前对话对象名、角色胶囊（`前台秘书` vs `后台数字员工`）、会话名与链路状态。
- **后台数字员工直连返回条**：当切换至后台数字员工时，顶栏下方展示紧凑可点击条（`当前直连后台数字员工「...」` + `返回前台秘书` 按钮），避免用户在后台员工会话中迷路。
- **消息内委派 / 任务胶囊**：默认折叠以降低信息噪声；点击「详情」时按需请求 `POST /api/v1/employee_collab/list` 展示实时接单状态（`open` / `accepted` / `answered` / `rejected`）、回复摘要，并提供一键 `直达员工会话` 与关联任务 `查看任务` 跳转按钮。
- **分区切换面板（`ManagerSessionSwitcherSheet`）**：
  1. `前台接待 / Front-Desk Secretary`（带 `统一入口 / Reception` 标识）；
  2. `后台数字员工（领域负责人） / Digital Employees (Domain Leaders)`（仅列活跃员工，显示 `busy` 与进行中任务数；已停用/已归档员工默认折叠在底部 `DisclosureGroup` 内）；
  3. `会话 / Sessions`（前台秘书支持新建/重命名/归档多会话；后台数字员工清晰提示直连领域会话机制）。

### 4.3 Tab 2：后台工作台
- **后台数字员工在岗状态条**：横向紧凑筛选条（`全部` + 各活跃后台员工 chip，带忙碌状态点与活跃任务数）；选中某员工后出现紧凑动作条支持一键 `直达对话` 或 `清除筛选`。
- **双视图分段切换**：`按状态 / By Status`（待你关注 / 进行中 / 近期与已结束）与 `按项目 / By Project`（按 `projectName` 分组，活跃项目优先排序，每行卡片附带负责数字员工徽章）。
- **左滑归档**：对 `task.isArchivable` 且设备具备写权限的任务行提供 `.swipeActions` 左滑归档与长按 `.contextMenu` 归档。

### 4.4 全局双语设置
- `ServersView` 新增「应用偏好 / App Preferences」分区，提供 `跟随系统 / 中文 / English` 语言切换器，即时驱动全应用所有 Tab 与发送语言参数。

---

## 5. 异常兜底与验证方案

- **向下兼容**：旧版服务端缺失 `archived`、`project_id` 或 `/api/v1/tasks/page` 失败时，自动降级为 `archived = false` 与 `snapshot.activeTasks` 展示，不阻塞启动。
- **只读配对设备**：`scope.allowsWrites == false` 时隐藏新建会话、禁用归档左滑与写操作按钮。
- **验证矩阵**：
  1. `LooperKit` Swift 6 严格并发编译与全量 `swift test`（新增 `SecretaryAndDigitalEmployeesTests` 覆盖模型解码、回执解析、API 契约、乐观归档回滚、语言偏好与 Simulator 参数）；
  2. `xcodegen generate` + `xcodebuild` 完整构建 `LooperApp` + 两个 Extension；
  3. iOS Simulator（`iPhone 18 Pro`）连接独立隔离的本地 loopback 模拟服务（不触碰线上/本机活跃 `:8767`），采集 6 张 `zh` Light + `en` Dark 实机渲染截图；
  4. 独立 UX Evaluator 只读用户视角门禁审核。
