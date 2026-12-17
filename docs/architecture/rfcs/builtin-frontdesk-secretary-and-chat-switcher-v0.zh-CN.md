# RFC / ERD: 内置前台秘书身份固化、后台数字员工拆分迁移与工作台对话切换器

- **状态**: 实施中（Tier L2）
- **范围**: `looper/agents/manager_consolidation.py`、`looper/agents/v1_domains/digital_employees.py`、`looper/agents/mobile_auth.py`、`web/src/components/work-agent-sessions.tsx`、`web/src/pages/work.tsx`、`web/src/components/digital-employee-roster-pane.tsx`、`web/src/components/digital-employee-config-panel.tsx`、`web/src/lib/api-digital-employees.ts`
- **相关文档**: `docs/architecture/agent-system.md`、`docs/design.md`

---

## 1. 背景与目标

Looper 架构定义了两层数字员工协作模型：
1. **内置前台秘书（`id = "manager"`，`builtin = true`，`routing_mode = "global"`）**：系统默认且唯一的前台统一接待入口，负责日常综合问答、轻量指令秒回，以及在识别到领域任务时通过 `looper_delegate` 无感转交后台数字员工；
2. **后台数字员工（`id = "manager-<key>"`，`builtin = false`，`routing_mode = "explicit_only"`）**：各业务/研发领域的独立负责人，拥有各自的 Playbooks、任务模板、群聊绑定与路由规则，接受前台秘书委派，同时也允许用户在工作台中直接切换过去一对一沟通。

当前存在三处产品体验缺口：
1. **内置前台秘书身份不明确**：Web/Desktop 默认将 `id = "manager"` 的通用名渲染为「数字员工」而非「前台秘书」，且在「数字员工中心」左侧目录中未将内置前台秘书与后台数字员工分区标识；
2. **工作台缺少「默认跟秘书聊 + 随时切换后台数字员工聊」入口**：`Work 工作台` 左侧 `前台协同` 仅展示 `manager` 会话，对话顶栏也无角色标签和对象切换器，导致用户无法在工作台中主动切换去和后台数字员工直连对话或一键切回前台秘书；
3. **历史归并实例缺少一键拆分回「前台秘书 + 后台数字员工」能力**：如果早期将领域模板、Playbooks、群聊绑定和路由规则合并到了内置 `id = "manager"` 上，用户就会处于「拿后台领域员工当前台用」的状态，缺少原子化的拆分操作将其提取为独立后台数字员工并还原干净的内置前台秘书。

---

## 2. 方案设计

### 2.1 后端原子拆分引擎与 API（`POST /api/v1/digital_employees/split_to_backoffice`）
在 `looper/agents/manager_consolidation.py` 中实现 `consolidate_managers` 的对称逆操作 `split_to_backoffice(...)`，并在 `looper/agents/v1_domains/digital_employees.py` 注册为 `digital_employees.split_to_backoffice`（`risk="write"`, `operator_only=True`, `level=ActionLevel.INSIDE`，加入 `mobile_auth._READ_ONLY_DENIED_OPS`、`tests/operation_levels.json`、`tests/test_tool_levels.py`、`tests/test_digital_employee_autonomy.py`、`tests/test_task_drafts_db.py`）：

- **入参**：
  - `target_key: str`（必填，1–32 位 `[a-z0-9-]`，规范化为 `manager-<slug>`）；
  - `target_name?: str`（默认继承当前 `id = "manager"` 的自定义名称，若为通用名则取 `target_key`）；
  - `secretary_name?: str`（默认 `"前台秘书"`）；
  - `keep_template_keys?: list[str]`（默认 `["bugfix"]`，不迁移的通用模板 key）；
  - `move_templates?: bool`（默认 `true`）；
  - `move_playbooks?: bool`（默认 `true`）；
  - `move_bindings_and_rules?: bool`（默认 `true`，迁移 `manager_chat_bindings`、`routing_rules`、`digital_employee_triggers`、`digital_employee_entity_watches` 与活跃 `work_ledger` 条目）；
  - `enable_delegation?: bool`（默认 `true`，写入 `system_settings['manager.delegation.enabled'] = 'true'`）；
  - `dry_run?: bool`（默认 `false`）。
- **核心事务逻辑**：
  1. 校验目标 ID 不能是 `"manager"`；若 `managers` 表已存在未删除的同 ID 记录则拒绝（`409`）；若存在软删除记录（`deleted_at IS NOT NULL`）则安全重新激活（`deleted_at = NULL`）并从 `managers.archived_ids` 移除，否则创建新行。
  2. 目标后台员工配置：`routing_mode = "explicit_only"`、`enabled = True`、`idle_timeout_seconds = 1800`、`tools = "all"`、`task_scope = "all"`，承接原 `manager` 的领域描述、路由提示、领域别名（剔除 `管家/main/default/秘书/secretary/前台`）以及所选模板/Playbooks/群绑定/路由规则/触发器/Watch/活跃账本。
  3. 重置内置 `id = "manager"` 为干净的前台秘书：`name = secretary_name`、`routing_mode = "global"`、`routing_aliases = ["秘书", "secretary", "前台"]`、标准前台秘书描述与路由提示、`system_prompt = NULL`、`enabled = True`。
  4. 按需开启 `manager.delegation.enabled = "true"` 并同步内存中的 `fleet` 管理器列表，无需重启即生效。
  5. 返回结构化计数摘要（`dry_run`、`secretary_id`、`secretary_name`、`target_manager_id`、`target_name`、`reactivated_deleted`、`moved_templates`、`moved_playbooks`、`moved_chat_bindings`、`moved_routing_rules`、`moved_triggers`、`moved_watches`、`moved_ledger_items`、`delegation_enabled`）。

### 2.2 前端：内置前台秘书展示与工作台双模对话切换
1. **默认前台秘书命名（不改 `seeds.sql` 兼容所有既有后端测试）**：
   - `work-agent-sessions.tsx` 中 `DEFAULT_DIGITAL_EMPLOYEE_NAME` 升级为 `"前台秘书"`；`digitalEmployeeDisplayName` 将空值 / `"管家"` / `"Manager"` / `"Manager (管家)"` / `"数字员工"` / `"Digital Employee"` 统一呈现为 `"前台秘书"`（英文模式 `"Front-Desk Secretary"`），同时完整保留用户自定义名称。
2. **Work 工作台默认跟秘书聊 + 随时切换后台数字员工**：
   - 左侧 `WorkAgentSessions` 保留「前台秘书会话」作为默认主区；存在启用的后台数字员工时，在其下方渲染紧凑可折叠的「后台数字员工 / Digital Employees」直连列表（展示状态点与选中态，点击直接切到该员工会话）。
   - `pages/work.tsx` 对话顶栏展示角色徽章（`前台秘书` vs `后台数字员工`）；当有多个启用数字员工时展示紧凑下拉切换器（`data-work-manager-switcher`）；当处于后台数字员工直连会话时显示一键「返回前台秘书」按钮。
3. **数字员工中心分区与一键拆分入口**：
   - `DigitalEmployeeRosterPane` 将活跃员工明确分区为「前台接待（内置）」与「后台数字员工」，底部保留折叠的「已归档」抽屉。
   - `DigitalEmployeeConfigPanel` 在查看内置前台秘书（`manager.builtin`）时提供可展开的「拆分为后台数字员工（恢复内置前台秘书）」操作卡片，先执行 `dry_run` 预览影响清单，确认后执行拆分并刷新列表。

---

## 3. 边界、异常兜底与验收

- **不破坏浏览器 stand-in 守卫**：复用既有 `fetchManagers()` 与 `fetchChatTargets()`，不新增全局启动级 `/api/v1/*` 请求。
- **不破坏既有后端默认关闭测试**：不修改 `seeds.sql` 的 `'Manager'` 字面量，仅在 UI 展示层和显式 `split_to_backoffice` 迁移中命名前台秘书，并在 `test_task_drafts_db.py` 等 5 处门禁登记新操作。
- **验收**：
  1. Python 单测与门禁测试（`test_manager_consolidation.py`、`test_api_v1_document.py`、`test_tool_levels.py`、`test_digital_employee_autonomy.py`、`test_task_drafts_db.py`）；
  2. Web 全量 Vitest + `vite build` + `oxlint` + Playwright 中/英明暗截图；
  3. 独立 UX Evaluator 门禁审核。
