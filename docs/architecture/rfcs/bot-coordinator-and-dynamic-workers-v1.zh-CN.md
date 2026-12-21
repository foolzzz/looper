# ERD：两层智能体模型收敛 —— `Bot`（Coordinator / 包工头，默认「秘书」）+ 动态 `Worker` + `Connectors`

- **状态**：已定稿，实施中
- **目标**：消除产品与提示词中 `Bot`、`数字员工`、`常驻专岗`、`Worker` 四层概念重叠，收敛为与主流桌面智能体工作站一致的极简两层模型。

---

## 1. 背景与问题定义

此前系统在多次演进中累积了 3 处概念错位：

1. **把 IM 渠道连接器误定义为 `Bot`**：`Settings → Channels` 与渠道配置文案将飞书/Telegram 接入凭证称作「机器人 / Bot」（`Add a ... bot`），而真正常驻的智能体又叫「数字员工 / 管家 / Manager」，导致语义冲突。
2. **引入了与 Bot 和 Worker 重叠的第三物种「常驻专岗（Resident Specialists）」**：工作台左栏单独展示 `常驻专岗` 分区，Live Worker 顶栏露出 `沉淀为常驻专岗` 按钮，项目页露出 `常驻专岗` Tab。需要用户长期直聊的实体本就是 **Bot**，而任务执行层面的席位应由 Bot 动态维护。
3. **常驻协调者命名割裂**：界面同时出现「数字员工」「Digital Employee」「后台数字员工」「前台秘书」「管家」等多个称呼，增加操作者心智负担。

---

## 2. 收敛后的两层模型

| 层级 | 实体 | 角色定位 | 生命周期与边界 |
| :--- | :--- | :--- | :--- |
| **L1 常驻协调层** | **Bot / Bots** | **Coordinator（调度者 / 包工头）** | 一等常驻个体：接需求、维护记忆与 Playbooks/Schedules、按需把具体开发与排查工作**动态派给 Workers 并维护其生命周期**、拍板裁决并汇总交付。内置默认 Bot（`id="manager"`）默认名为 **「秘书」（Secretary）**，作为面向用户的默认协调者。 |
| **L2 动态执行层** | **Worker / Workers** | **Executor / Reviewer（干活与跟审席位）** | 无独立顶层员工身份；由某个 Bot 在具体 Task / Worktree 下动态创建、指挥（`steer` / `send`）、唤醒（`resume`）或回收（`release` / `abandon`）。用户可直接在任意 Task 下展开并点击进入任一 Worker 会话插手。 |
| **外部接入属性** | **Connector（连接器）** | **Bot 的外部渠道与触发入口** | 飞书、Telegram、GitHub、Webhook 均作为挂在某个 Bot 名下的连接器（`Add a ... connector`），不再把通道凭证称作 Bot。 |

---

## 3. 核心改动设计

### 3.1 后端提示词与契约（保持默认关闭基线零回归）
- 保持 `DEFAULT_SYSTEM_PROMPT`（受默认关闭 golden fixture `tests/fixtures/model_calls/intents-rules-off.json` 保护）与全部底层物理表名（`managers`、`channel_configs`、`live_worker_dispatches`）、`/api/v1/*` 路由路径和 Schema 不变，确保零数据库迁移、零外部 API 破坏。
- 更新激活态的 `LIVE_WORKERS_CONTRACT`（`looper/agents/tiers/manager.py`）与 `DELEGATION_CONTRACT` / `REFUSAL`（`looper/agents/ops/delegate.py`），明确 Bot 的 **Coordinator（调度者 / 包工头）** 职责定位（内置默认 Bot 为面向用户的协调者「秘书」/ Secretary，Peer Bots 为领域协调者），以及 Workers 均由 Bot 按任务动态拉起和维护。

### 3.2 前端界面与路由收敛（`web/src/`）
1. **默认 Bot 命名收敛为「秘书 / Secretary」**：
   - `work-agent-sessions.tsx`：`DEFAULT_DIGITAL_EMPLOYEE_NAME = "秘书"`（导出 `DEFAULT_BOT_NAME` 别名）；将空值及历史默认名（`管家`、`数字员工`、`前台秘书`、`Manager`、`Digital Employee`、`Front-Desk Secretary`、`Secretary`）规范化为 `秘书`（英文界面显示 `Secretary`），保留显式自定义名称。
   - `digital-employee-roster-pane.tsx`：`formatEmployeeDisplayName` 在 `en` 下将默认 `manager` 渲染为 `Secretary`，分区标题统一为「默认协调者 / Default Coordinator」与「Bots」。
2. **一级导航与路由别名**：
   - `sidebar.tsx`：原「数字员工 / Digital Employee」入口改为 **`Bots`**（图标切换为 `Bot`）。
   - `App.tsx`：`#bots`（及 `#bots/...`、`#work/view/bots...`）无缝路由至 Bots 管理中心，旧 `#employee` 路由完全兼容。
3. **下线独立「常驻专岗（Specialists）」UI 入口**：
   - `work-list.tsx`：移除工作台左栏独立的 `常驻专岗` 分区。
   - `live-worker-panel.tsx`：移除 Live Worker 顶栏的 `沉淀为常驻专岗` 按钮与弹窗。
   - `project.tsx`：移除项目页 `常驻专岗 / Specialists` Tab（保留底层 API 与独立模块文件以确保既有后端冻结测试与组件单测兼容）。
4. **全局文案统一与连接器正名**：
   - 工作台（`work.tsx`、`work-agent-sessions.tsx`、`work-task-manager-model.tsx`、`work-now.tsx`、`work-draft.tsx`）、Bots 管理中心（`digital-employee-hub.tsx`、`digital-employee-config-panel.tsx`、`digital-employee-studio.tsx`、`proactive-governance-card.tsx`）、任务与设置页（`task-detail.tsx`、`tasks.tsx`、`settings.tsx`、`dashboard.tsx`、`command-palette.tsx`、`composer-autocomplete.tsx`、`run-tree.tsx`、`status-card.tsx`）统一改称 **Bot / Bots** 与 **秘书 / Secretary**。
   - `channel-settings.tsx`：将「Add a ... bot / Manager」修正为「Add a ... connector / Bot」，明确外部 IM 通道是挂在 Bot 上的连接器。

---

## 4. 验收标准
- 前端全量 Vitest（含更新后的 `sidebar`、`work-agent-sessions`、`work-list`、`work-task-agents`、`digital-employee-hub`、`channel-bots`、`live-worker-panel`、`specialists-workbench` 等测试）与 `tsc -b && vite build` 全绿。
- 后端 `test_secretary_delegation.py`、`test_api_v1_document.py`、`test_changelog_fragment_check.py`、`test_advisor_off.py` 全绿，零新增启动 `/api/v1/*` 请求。
- 独立 UX 评审核验：`zh`/`en` 双语与明暗主题一致，可见界面无残留「数字员工」「常驻专岗」「Add a ... bot」错位表述。
