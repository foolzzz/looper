# RFC：工作台原地数字员工控制中心（Digital Employee Hub）

- 状态：实施中
- 适用范围：`web/`
- 关联文档：[工作台项目任务树与自包含原地导航壳](./workstation-project-tree-inplace-shell.zh-CN.md)、[数字员工自治架构 V1](./digital-employee-autonomy-v1.zh-CN.md)、[主动投递治理](./proactive-delivery-v0.zh-CN.md)、[事件分诊](./event-triage-v0.zh-CN.md)、[产品设计与界面规范](../../design.md)

## 1. 背景与目标

当前数字员工的核心治理与配置能力分散在多个设置页与项目页中：

1. **职责手册、触发器、实体盯防与信任矩阵（`DigitalEmployeeStudio`）** 深藏在 `Settings → Managers` 折叠面板内，操作者在工作台日常协作时必须跳离 `#work`；
2. **主动投递降噪预设与历史待办清理（`ProactiveGovernanceCard`）**、**意图规则（`IntentRulesSettings`）** 与 **事件分诊开关及每日轮次预算（`triage_settings`）** 分别位于不同的设置子页和定时任务编辑面板中，缺少统一入口和状态总览；
3. 上述治理组件此前存在中英文混排问题，未能随工作台侧栏 `中文 | EN` 切换器实时切换语言，且缺少一键化降噪档位与快速积压清零交互。

本方案在 `Work` 工作台原地壳内引入 **数字员工中心（`#work/view/employee`）**：

- **零跳出原地导航**：在全局侧栏提供「数字员工 / Digital Employee」直达入口，点击后路由至 `#work/view/employee`，保持工作台壳与左栏上下文不销毁；
- **一屏聚合与三页签分层**：顶部提供数字员工切换器与紧凑状态总览条（活跃职责手册、活跃实体盯防、待审学习提案、主动投递降噪状态、事件分诊状态），主体按「职责与盯防」「主动治理与降噪」「意图规则」三页签组织；
- **全量双语本地化**：`DigitalEmployeeHubPage`、`DigitalEmployeeStudio`、`ProactiveGovernanceCard` 与 `IntentRulesSettings` 统一接入 `useWorkLocale()`，与侧栏 `中文 | EN` 切换即时联动；
- **一键降噪与注意力积压清零**：为 `ProactiveGovernanceCard` 增加三档快速治理预设与历史待办时间窗口快捷按钮，形成「一键预览（`dry_run: true`）→ 一键确认（`dry_run: false`）」的低摩擦安全闭环。

## 2. 路由与原地壳架构

### 2.1 路由扩展（`web/src/lib/work.ts`）

- 将 `"employee"` 加入 `WorkEmbeddedViewPage` 联合类型与 `WORK_EMBEDDED_VIEW_PAGES` 集合；
- `workViewSub("employee")` 生成 `"view/employee"`；
- `workSelection("view/employee")` 解析为 `{ kind: "view", page: "employee", sub: "", query: "" }`；
- `workSubFromHash("#employee")` 与 `workSubFromHash("#work/view/employee")` 均映射至 `"view/employee"`。

### 2.2 侧栏入口与原地承载（`sidebar.tsx` & `work.tsx`）

- **Sidebar**：在一级导航中紧随 `Work` 之后新增「数字员工 / Digital Employee」按钮，点击时将 `window.location.hash` 更新为 `#work/view/employee` 并关闭移动端抽屉；当 `activePage === "work"` 且当前哈希指向 `#work/view/employee` 时高亮「数字员工」导航项，避免与 `Work` 双重高亮。
- **WorkPage**：在 `EMBEDDED_VIEW_LABELS` 新增 `employee: { zh: "数字员工", en: "Digital Employee" }`，当 `selection.kind === "view" && selection.page === "employee"` 时在工作台主画布原地渲染 `<DigitalEmployeeHubPage />`。

## 3. 数字员工中心界面与交互设计

遵循 `docs/design.md` 设计令牌（复用 `bg-background`、`bg-muted/60`、`border-border`、`Card`、`Badge`、`Button`、`Input`、`Switch`、`ConfirmDialog`，兼容暖浅色纸张模式与深色模式，窄屏单列、宽屏网格自适应）。

### 3.1 顶部控制栏与状态总览条

- **数字员工下拉选择器**：通过 `fetchManagerRoster`（聚合 `/api/v1/managers/list` 与 `/api/v1/operator_chat/targets`）加载启用中的数字员工列表，默认选中 `"manager"`，显示名经 `digitalEmployeeDisplayName` 归一化并在英文模式下展示 `Digital Employee`；切换员工时实时重新拉取该员工的摘要计数与 Studio 内容。
- **紧凑状态总览条**：并行调用只读接口并容错降级（单项失败显示 `–`，不阻塞页面）：
  - 活跃职责手册数：`listPlaybooks(selectedId)` 中 `enabled === true` 的数量；
  - 活跃实体盯防数：`listEntityWatches(selectedId)` 中 `state !== "resolved"` 的数量；
  - 待审学习提案数：`listLearningProposals(selectedId)` 中 `status === "pending"` 的数量；
  - 主动投递降噪状态：`POST /api/v1/proactive_delivery/get` 返回的 `enabled`；
  - 事件分诊状态：`POST /api/v1/triage_settings/get` 返回的 `enabled` 与 `max_turns_per_day`。

### 3.2 三页签布局

1. **`职责与盯防 / Playbooks & Watches`**
   - 直接渲染默认展开的 `<DigitalEmployeeStudio key={selectedId} managerId={selectedId} managerName={selectedName} defaultOpen onDataMutated={refreshSummary} />`，在工作台内一步管理 Playbooks、Triggers、Watches、Trust Matrix、Role Templates、Scratchpad Tidy、Event Bus、Learning Proposals、Collab & Heartbeat 与 Connector Vault。
2. **`主动治理与降噪 / Governance & Noise`**
   - 上方渲染 `<ProactiveGovernanceCard onApplied={refreshGovernance} />`；
   - 下方渲染内联 **事件分诊（`Event Triage`）** 卡片，直连 `/api/v1/triage_settings/get` 与 `/api/v1/triage_settings/update`：
     - 开关切换 `enabled`；
     - 数值输入与保存按钮修改 `max_turns_per_day`（客户端校验 1–100 整数）；
     - 完整支持后端高危写操作的二次确认协议（`202 needs_confirmation` → `ConfirmDialog` → `confirmV1`）及直接成功响应，保存后同步刷新顶部总览条。
3. **`意图规则 / Intent Rules`**
   - 渲染 `<IntentRulesSettings />`，支持规则优先级列表、启停切换、创建/编辑/删除及风险声明确认闭环。

## 4. 双语治理预设与注意力积压清零体验

### 4.1 三档快速治理模式（`ProactiveGovernanceCard`）

在参数表单上方提供 3 个快速档位按钮，点击后一键填入推荐参数并高亮当前匹配档位，随后可一键 Dry-Run 预览或原子应用：

| 档位 | `preset` | 免打扰窗口 | 每日私聊上限 | 工作日晨报 |
|---|---|---|---|---|
| 安静托管 / Quiet | `quiet_only` | `22:00–08:00` | `0` | 关闭 |
| 标准办公 / Balanced | `digital_employee_balanced` | `22:00–08:00` | `5` | 开启 |
| 高敏值守 / High-Alert | `digital_employee_balanced` | `23:00–07:00` | `15` | 开启 |

### 4.2 注意力积压两步安全清零

在陈旧待办小时阈值输入框旁提供 3 个时间窗口快捷按钮：

- `24h+`（`older_than_hours: 24`）
- `72h+`（`older_than_hours: 72`）
- `1h+ 全部积压 / All (1h+)`（`older_than_hours: 1`）

点击任一快捷按钮后自动回填小时数并立即执行安全的 `dry_run: true` 预览（`/api/v1/attention/acknowledge_stale`），在预览结果区展示命中条数与分类统计，并提供一键确认按钮触发 `dry_run: false` 批量确认归档（记录审计 `batch_id`，绝不删除底层任务、关卡或定时任务）。

## 5. 双语本地化边界与兼容性

- `ProactiveGovernanceCard`、`DigitalEmployeeStudio`、`IntentRulesSettings` 与 `DigitalEmployeeHubPage` 均通过 `useWorkLocale()` 订阅全局语言状态；
- 当 `localStorage["looper.locale"]` 未显式设置时默认保持中文视图以兼容既有工作台默认体验；显式选择 `EN` 或 `中文` 时，全部页签、标题、表单标签、徽标、空态、按钮、错误与状态提示实时切换。

## 6. 验证计划

1. **单元测试（Vitest）**：
   - `web/src/pages/digital-employee-hub.test.tsx`：覆盖员工列表加载与切换、顶部 5 项状态摘要、三页签切换、事件分诊开关与每日轮次更新（含 `needs_confirmation` 确认链路）以及中英文切换；
   - `web/src/components/proactive-governance-card.test.tsx`：覆盖三档快速治理模式回填与提交、注意力积压快捷窗口「一键预览 → 一键确认」以及中英文切换；
   - `web/src/components/digital-employee-studio.test.tsx` 与 `web/src/components/intent-rules-settings.test.tsx`：覆盖既有交互流程与中英文双语断言；
   - `web/src/lib/work.test.ts`、`web/src/components/sidebar.test.tsx`、`web/src/pages/work.test.tsx`：覆盖 `employee` 内嵌视图路由解析、侧栏导航项点击与高亮、以及工作台原地渲染不卸载 `WorkList`。
2. **构建与变更日志校验**：
   - `npm --prefix web run build` 确保 TypeScript 类型检查与生产包构建通过；
   - `uv run --extra test python -m pytest tests/test_changelog_fragment_check.py -q` 验证变更日志片段合规。
