# Unified Digital Employee Consolidation Engine & Legacy Session Continuity

> 状态：Implemented
> 目标：提供幂等、可预览、非破坏性的多场景 Manager 归并引擎（`digital_employees.consolidate_managers`）、历史场景会话无缝连续浏览能力，以及设置页一键预览与归并交互。

---

## 1. 背景与目标

在早期多场景架构中，用户会为不同职责创建多个场景 Manager（`manager-<key>`），每个实例独立维护 `system_prompt`、任务模板、路由规则、群聊绑定、触发器归属与工作账本范围。随着 On-Demand Playbooks、统一工作台与唯一数字员工范式落地，长期维护多个常驻场景实例会带来显著问题：

1. **记忆与上下文割裂**：同一用户在不同场景实例间切换导致会话、账本与背景上下文分散。
2. **资源与配置冗余**：多进程常驻占用配额与内存，路由规则和群聊绑定难以维护。
3. **历史连续性风险**：直接删除场景 Manager 会破坏旧对话的可达性或因关联任务/调度/绑定而被拒绝。

本方案提供一条 **Dry-Run 先行、幂等、非破坏性** 的归并路径：将符合条件的场景 Manager 能力（Prompt、路由别名、任务模板、路由规则、群聊绑定、触发器与未完结工作账本项）收拢至唯一主数字员工（`id="manager"`），并将原场景实例优雅停用（`enabled=false, routing_mode="off"`），同时在工作台会话栏持续聚合其历史对话以便随时查阅。

---

## 2. 归并引擎契约（`digital_employees.consolidate_managers`）

### 2.1 接口与权限

- **Operation ID**：`digital_employees.consolidate_managers`
- **HTTP 路由**：`POST /api/v1/digital_employees/consolidate_managers`
- **访问控制**：`operator_only=True`，`risk="write"`，`level=ActionLevel.INSIDE`，并纳入移动端只读设备拒绝列表（`mobile_auth._READ_ONLY_DENIED_OPS`）。
- **安全默认值**：`dry_run` 默认为 `true`，未显式确认应用前不执行任何数据库写操作。

### 2.2 请求参数

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `source_manager_ids` | `string[]`（可选） | `null` | 指定要归并的场景 Manager ID 列表；禁止包含 `"manager"`。省略时按策略自动选择候选。 |
| `include_explicit_only` | `boolean` | `false` | 自动选择时是否包含 `routing_mode="explicit_only"` 的场景实例。默认保留不归并。 |
| `include_disabled` | `boolean` | `true` | 自动选择时是否包含已禁用的场景实例（确保配置与未迁移资源收敛）。 |
| `rename_default_to` | `string \| null` | `"数字员工"` | 当主 Manager 当前名称为空或历史默认名（`""` / `"管家"` / `"Manager"` / `"Manager (管家)"`）时将其规范化为该名称；传 `null` 或空串则跳过重命名。 |
| `dry_run` | `boolean` | `true` | `true` 仅生成结构化预览且零写入；`false` 在单事务内原子执行并刷新运行态 Fleet。 |

### 2.3 候选筛选与 `explicit_only` 默认保留原则

1. 显式传入 `source_manager_ids` 时：
   - 拒绝 `"manager"`（返回 400 `invalid`）；
   - 校验所有 ID 均存在且未软删除（否则返回 404 `not_found`）；
   - 按显式列表执行归并，其余场景 Manager 记入 `skipped_sources`（`reason="not_selected"`）。
2. 未传 `source_manager_ids` 时：
   - 遍历全部未删除的场景 Manager（`id != "manager"`）；
   - 若 `enabled=false` 且 `include_disabled=false`：跳过（`reason="disabled"`）；
   - 若 `routing_mode == "explicit_only"` 且 `include_explicit_only=false`：跳过（`reason="explicit_only"`），保护仅通过显式 `#alias`、`/as` 或独立绑定使用的专用实例；
   - 其余纳入 `sources_to_consolidate`。

### 2.4 返回结构

`dry_run=true` 与 `dry_run=false` 返回一致的强类型结构：

- `dry_run` / `applied` / `target_manager_id`（固定 `"manager"`）
- `sources_to_consolidate`：选中的源 Manager 列表及退休前状态
- `skipped_sources`：被跳过的源 Manager 及跳过原因（`explicit_only` / `disabled` / `not_selected`）
- `playbooks_to_upsert`：待创建/更新/保持不变的 Playbook 列表（含 `slug`、`title`、`trigger_keywords`、`sop_markdown`、`action`）
- `templates_to_migrate`：待迁移的任务模板映射（`source_key -> target_key` 与 `action`）
- `routing_updates`：路由规则（`routing_rule`）、群聊主绑定（`chat_binding`）及群聊候选池（`chat_binding_pool`）更新清单
- `trigger_updates`：独占触发器（`manager_owned_triggers`）归属迁移清单
- `ledger_items_to_merge`：未完结工作账本项（`open` / `blocked` / `waiting_external`）重归属清单
- `aliases_to_add` / `aliases_overflow`：合并到主 Manager 的路由别名及超出上限（12 个）的溢出别名
- `rename_default`：主 Manager 默认名称规范化计划（或 `null`）
- `retired_manager_ids`：将停用或已停用的源 Manager ID 列表

---

## 3. 资产迁移与幂等规则

所有写操作在 `dry_run=false` 时于单一数据库事务内执行（先通过 `lock_managers` 串行化管理器写锁），提交后再异步触发 `fleet.apply(...)` 同步常驻进程。

### 3.1 Playbook 幂等编译

- 对每个拥有非空 `system_prompt` 或 `routing_hint` 的选中源 Manager，在 `manager_id="manager"` 上编译确定性 `slug = f"consolidated-{source_key}"`（自动规范化并截断至 64 字符以内，符合 `playbooks.normalize_slug`）。
- `title` 取源 Manager 名称。
- `trigger_keywords` 由源 `routing_aliases` 与 `routing_hint` 分词/短语去重派生；若两者皆空则回退到 `[title, source_key]`。
- `sop_markdown` 完整保留原 `system_prompt`，并附带原简介、路由提示及 `scope_project_ids` 项目范围说明。
- **幂等性**：若 `("manager", slug)` 已存在且标题、关键词、正文及启用状态完全一致，则标记 `action="unchanged"` 且不触发无意义的版本号递增。

### 3.2 任务模板迁移

- 复制每个源 Manager 的 `manager_task_templates` 到 `"manager"`（不删除源模板，避免触发历史调度外键约束）。
- Key 冲突与幂等策略：
  1. 若 `"manager"` 尚无 `source_key`，直接复用 `source_key`；
  2. 若 `"manager"` 已有同名 `source_key` 且全部模板字段一致，标记 `action="unchanged"`，杜绝重复归并产生冗余副本；
  3. 若 `"manager"` 已有不同内容的同名模板，则使用确定性前缀 `<source_key>-<template_key>`（严格满足数据库 32 字符与 `^[a-z][a-z0-9_-]{0,31}$` 约束，超长时附带短确定性哈希后缀）。

### 3.3 路由规则、群聊绑定与触发器迁移

- **路由规则（`routing_rules`）**：
  - `action="route_to"` 且 `target_manager_id` 为被归并源时，改指向 `"manager"`；
  - `action="narrow_pool"` 且 `pool_manager_ids` 包含被归并源时，将其替换为 `"manager"` 并保序去重。
- **群聊绑定（`manager_chat_bindings` 与 `chat_binding_managers`）**：
  - 主绑定指向源 Manager 时改指 `"manager"`，并清理同一群聊在 `chat_binding_managers` 中重复的 `"manager"` 行；
  - 辅助候选池行指向源 Manager 时，若主绑定已是 `"manager"` 或池中已存在 `"manager"` 则去重移除，否则改指 `"manager"`；
  - 遵循数据库不可变触发器约束，不修改 `channel_configs.manager_id`。
- **触发器归属（`manager_owned_triggers`）**：
  - 将指向被归并源的 schedule/webhook 独占绑定改指向 `"manager"`。

### 3.4 工作账本（Work Ledger）合并

- 筛选归属源 Manager（`ledger_items.owner_kind='manager' AND owner_ref=source_id` 或其 `add` 事件 `ledger_events.manager_id=source_id`）且工作分桶属于 `open` / `blocked` / `waiting_external` 的活跃条目；已完结条目（`done` / `cancelled` / `superseded` / `expired`）保持历史归属不动。
- 将活跃条目重归属至默认数字员工作用域：
  - `ledger_items.owner_ref`（当 `owner_kind='manager'`）更新为 `"default"`；
  - 对应 `add` 事件的 `ledger_events.manager_id` 更新为 `"manager"`（满足 `REFERENCES managers(id)` 外键且与 `ledger._manager_scope_clause("default")` 口径一致）。
- 全量保留既有 `ledger_events`、备注（notes）与时间戳，不做任何删除。

### 3.5 别名合并、默认名规范化与非破坏性停用

- **别名合并**：将选中源的 `routing_aliases` 去重并合入 `"manager"`，严格受 `ROUTING_ALIASES_MAX`（12）上限约束；超出上限的别名记入 `aliases_overflow` 而不报错，且从已停用源移除已合入的别名避免后续编辑冲突。
- **默认名规范化**：仅当主 Manager 当前名称为空或历史默认名（`""` / `"管家"` / `"Manager"` / `"Manager (管家)"`）且未与其他活跃 Manager 重名时更新为 `rename_default_to`，保留用户的自定义名称。
- **非破坏性停用**：将选中源 Manager 置为 `enabled=false, routing_mode="off"`。**绝不删除**其历史聊天消息（`chat_messages` / `chat_threads`）与历史任务（`tasks`）。

---

## 4. 历史会话无缝连续性（`work-agent-sessions.tsx`）

1. **名称规范化**：`digitalEmployeeDisplayName` 将空值、`"管家"`、`"Manager"` 与 `"Manager (管家)"` 统一规范化显示为 `"数字员工"`，显式自定义名称原样保留。
2. **统一会话聚合**：`fetchUnifiedManagerSessions("manager")` 在拉取主 `"manager"` 的聊天会话与命名操作员会话的同时，发现所有非删除的场景 `manager-*`（包括已归并停用的实例），并行拉取其历史会话并过滤 `message_count > 0` 的非空会话并入统一时间序列表（按 `sessionId` 去重且主 `"manager"` 优先）。
3. **来源标注与路由**：
   - 每条会话携带 `originManagerId`（主会话为 `"manager"`，历史场景会话为原 `manager-*`）及轻量 `originManagerLabel` 标签；
   - 点击会话时路由至 `onSelectSession(item.originManagerId, item.sessionId)`，可直接回看原场景完整对话历史；
   - 点击 `+`（新建会话）始终在统一 `"manager"` 下创建全新会话。

---

## 5. 设置页归并面板（`managers-settings.tsx`）

在 Settings → Managers 存在场景 Manager 时呈现 **"归并至唯一数字员工"** 面板：

1. 提供勾选框 **"同时归并仅显式调用 (explicit_only) 实例"**（默认不勾选）；
2. 一键 **"预览归并方案"**（调用 `POST /api/v1/digital_employees/consolidate_managers` 且 `dry_run: true`），清晰展示待归并/跳过实例、Playbook、模板、路由/绑定、触发器、账本项、别名及重命名差异摘要；
3. 提供 **"确认执行归并"**（`dry_run: false`），执行后自动刷新 Manager 列表与绑定状态并展示应用结果。

---

## 6. 验证计划

- **后端单测与契约测试**（`tests/test_manager_consolidation.py`、`tests/test_tool_levels.py`、`tests/test_digital_employee_autonomy.py`、`tests/test_api_v1_document.py`）：
  - OpenAPI schema 与 summary 规范、操作等级清单与移动端只读设备拒绝校验；
  - `dry_run=True` 严格零写入校验；
  - 拒绝 `"manager"` 作为源、未知 ID 返回 404、`explicit_only` 默认保留与显式包含；
  - Playbook 编译、模板 key 冲突与 32 字符约束、路由/群聊绑定/触发器/账本迁移、别名上限溢出不报错、默认名规范化与自定义名保留；
  - 连续两次执行的幂等性验证；
  - 非破坏性停用及 Fleet 刷新调用验证。
- **前端组件测试与构建**：
  - `web/src/components/work-agent-sessions.test.tsx`：验证默认名称归一化（含 `"Manager (管家)"`）、历史场景非空会话聚合与徽标展示、点击路由至 `originManagerId`、忽略空会话，以及 `+` 始终在 `"manager"` 创建新会话；
  - `web/src/components/managers-settings.test.tsx`：验证无场景实例时不渲染归并面板、有场景实例时默认不勾选 `explicit_only`、点击预览与确认执行的参数及状态刷新；
  - `npm --prefix web run build` 全量 TypeScript + Vite 生产构建通过。
