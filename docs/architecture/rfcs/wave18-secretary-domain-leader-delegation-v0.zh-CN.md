# ERD：五层研发组织模型与「前台总秘书 → 后台业务小 Leader」解耦委派架构（v0）

- **状态**：已拍板待实施（Tier L2）
- **适用范围**：`looper/agents/ops/delegate.py`、`looper/agents/ops/service.py`、`looper/agents/ops/tasks.py`、`looper/agents/tiers/manager.py`、`looper/agents/tiers/planner.py`、`looper/agents/employee_collab.py`、`looper/db/employee_collab_and_connectors.py`、`looper/agents/employee_soul_assembly.py`、`web/src/components/`、`docs/architecture/`
- **关联文档**：
  - [Agent System Architecture](../agent-system.md)
  - [Agent 通信流程与前后台产品边界架构](../agent-communication-flow.zh-CN.md)
  - [Digital Employee Autonomy Layer RFC (v1)](digital-employee-autonomy-v1.zh-CN.md)
  - [Digital Employee Hub & SOUL.md Assembly ERD](wave17-digital-employee-master-detail-soul-assembly-v0.zh-CN.md)

---

## 1. 背景与痛点

在既有实现中，所有数字员工（默认 `manager` 与场景 `manager-<key>`）处于平级前台位置，操作者在日常对话中交代事项时存在四个明显体验断层：

1. **填表式项目追问**：默认 `TOOLS_CONTRACT` 与 `DEFAULT_SYSTEM_PROMPT` 要求“未显式点名项目名时严禁自行选定项目、必须反问确认”，但日常口语化指令（如“查下刚报的超时告警，如果是昨天 PR 引的就提个修复”）很少携带底层 `Project` 标识，导致第一轮几乎必被追问。
2. **Manager 与 Project 边界混淆**：若把所有业务合入单个大管家，其名下挂十余个异构项目，上下文混杂且容易追问选项目；若将业务域管家绑死单一 Project，又违背真实研发协作——同一位业务域小 Leader（如 `manager-core`）往往同时跨需求开发仓（`core-api`）、告警排查项目（`core-alerts`）、QA 问题库（`core-qa`）与代码评审项目（`code-review`）统筹推进。
3. **领域 SOP 未透传至执行骨干**：`manager_playbooks` 此前仅在 Manager 对话回合按需匹配，后台任务的 `PlannerAgent` 无法直接继承所属业务小 Leader 的领域 Playbook。
4. **机器配置块刷屏与角色心智不清晰**：每次创建任务后，系统向聊天正文追加 8–10 行内部调度配置文本（目录路径、工作区模式、各角色模型配置）；同时各角色在产品心智上缺乏清晰的研发组织对应关系。

---

## 2. 五层研发组织心智模型（M:N 项目解耦）

Looper 将多智能体协作对齐真实高并发研发组织的五类岗位，实现**业务归属（Manager）与工作空间（Project）M:N 完全解耦**：

| 组织层级 | 系统实体 | 现实岗位对标 | 核心职责与边界 |
| :--- | :--- | :--- | :--- |
| **L1 前台接待层** | 默认数字员工 `manager`（`routing_mode="global"`） | **前台总秘书（Executive Secretary）** | 操作者唯一默认对话窗口。30 秒内只读查证/记忆/全局状态当场直答；专业业务域工作通过 `looper_delegate` 一轮零追问转交对应后台小 Leader；仅对互斥方向分叉或高危外部副作用请示操作者。 |
| **L2 业务负责层** | 后台专职数字员工 `manager-<domain>`（`enabled=true`, `routing_mode="explicit_only"`） | **业务小 Leader（Domain Leader）** | 按业务域划分，**与 `Project` M:N 解耦**（默认 `task_scope="all"` 或多项目白名单）。持有领域 `SOUL.md`、按需 `Playbooks`、`EntityWatches` 与 `L0–L3` 信任策略；接单后自主查重现有进行中任务（`looper_task_instruct`）或跨一个/多个相关 Project 创建并启动后台任务（`looper_task_create(..., start=True)`），绝不把“选哪个项目”抛回给操作者。 |
| **L3 单项目攻坚层** | `PlannerAgent`（`planner-<task_id>`） | **技术骨干（Tech Backbone）** | 深入具体 Project 工作区一线挑大梁：继承所属小 Leader 命中的领域 `Playbooks`，拆解严格校验的 `work / wait / gate` 步骤 DAG，督导施工并根据测试/CI 反馈动态 `accept / retry / replan`。 |
| **L4 独立会诊层** | `Advisor` / `NoProgressAdvisor` | **资深架构师（Principal Architect）** | 不参与日常流水线搬砖；在技术骨干遇到关键高风险关卡（`checkpoint`）或一线执行触发连续无进展死循环（`no_progress`）时独立跨模型会诊把关、给出破局方案。 |
| **L5 施工与评审层** | `WorkerPool`（`Worker` ⇄ `Reviewer`、`AgentRoom`、`WaitService`） | **一线研发与评审（Squad Engineers & Reviewers）** | 在隔离 `git worktree`（`step_workspaces`）中编码、写单测、运行校验与独立评审；`wait` 步由纯代码 `WaitService` 零 Token 轮询。 |

---

## 3. 核心架构与数据流设计

### 3.1 `looper_delegate` 委派协议与防环约束

新增操作者受控平台工具 `looper_delegate`（`looper/agents/ops/delegate.py`）：

- **动态挂载（兼容既有默认关闭基线）**：不修改静态 `MANAGER_TOOLS` 常量顺序；仅当 `scope.manager_id == "manager"` 且数据库中存在至少 1 个已启用的非默认数字员工（`enabled=true AND id != 'manager'`）时，由 `ManagerOps._with_delegate_tool` 动态暴露 `looper_delegate`，并在 `manager` 的系统提示词追加 `+DELEGATION_CONTRACT`、在 `Looper state` 中注入 `Domain leaders:` 名录（列出每位小 Leader 的 `id`、`name`、`routing_hint`/`description` 及项目视野）。当无活跃小 Leader 时零行为漂移。
- **输入契约**：
  - `to_manager_id`（必填）：目标后台业务小 Leader ID；
  - `subject`（必填，≤160 字）：委派事项简短标题；
  - `brief`（必填，≤8000 字）：包含操作者原始诉求、上下文线索与约束的完整交办说明（不强制绑定单一 Project）。
- **四道硬不变量**：
  1. **仅前台总秘书可发起 + 单跳防环（`hop_depth == 0`）**：非 `manager` 或已处于 `delegated_handoff` 上下文中的小 Leader 调用一律 `FORBIDDEN`，彻底杜绝多跳乒乓死循环。
  2. **严格操作者直接回合**：拒绝 `turn.autonomous`、群聊非操作者或非 `operator_call` 调用；注册进 `TAINTING_TOOLS` 保留外部线索污点传递。
  3. **类型化协作留痕**：通过既有 `employee_collab.send_collab_request(..., collab_kind="handoff", caller_tier="manager", hop_depth=0)` 写入 `employee_collab_requests`（生成 `collab_id = col-<12hex>`），执行单调能力交集校验。
  4. **异步接单信封与会话锚定**：发布全新 `message_id = correlation_id = "delegated-<collab_id>"` 的 `USER_MESSAGE` 信封至 `manager_address(to_manager_id)`，保留原渠道 `origin_channel_id`、`channel_context`（如 Web `session_id` 或 IM `chat_id`）及 `reply_route`，使小 Leader 后续在任意 Project 创建的任务均自动将 `GateCourier` 门禁与 `CompletionService` 完工汇报锚定回操作者原会话，同时不抢占前台秘书当前 SSE 回复流。

### 3.2 后台小 Leader 静默接单与反刷屏策略

目标小 Leader 收到携带 `metadata["delegated_handoff"]` 的信封时：

1. **零污染聊天历史**：不将内部合成的 `[DELEGATED FROM FRONT-DESK SECRETARY]` 交办文本写入操作者对话表的 `user` 气泡，也不向外推流式 `STATUS_UPDATE` / `turn.started`。
2. **M:N 跨项目统筹与回填**：小 Leader 自主调用 `looper_tasks` / `looper_task_instruct` / `looper_task_create(..., start=True)` 在一个或多个解耦项目上启动施工；`_create` 确保将新建 `task_id` 记入 `turn.task_ids`。回合结束时调用 `employee_collab.complete_delegation_intake(collab_id, response_text=..., task_ids=...)` 将 `task_ids` 合入 `payload_json` 并置状态为 `accepted`。
3. **按结果智能决定是否额外回话**：
   - **已成功新建或调度后台任务且无待确认高危项（`task_ids` 非空且 `not asked`）**：不再向聊天流重复发送冗长“任务已创建并启动 + 10 行配置”通知（前台秘书已回复自然语句 + 单行委派胶囊，后续进展由门禁与完工汇报自然送达）；
   - **未创建任务（直接只读答复结论）、需澄清、触发高危确认或执行异常**：自动加 `**[<小 Leader 名称>]** ` 前缀推送回操作者原会话，确保零静默吞消息。

### 3.3 小 Leader 领域 Playbook 自动透传至技术骨干 `PlannerAgent`

在 `PlannerAgent` 组装任务上下文时（`looper/agents/tiers/planner.py`），读取任务的 `manager_id`，从 `manager_playbooks` 匹配最多 3 条命中 `f"{title}\n{requirement}"` 的已启用领域 Playbook（fail-open，无数据库或无命中时返回空字符串），以 `## Domain Leader Playbooks (<manager_id>)` 段注入技术骨干提示词，打通“业务小 Leader SOP 沉淀 → 技术骨干拆解与一线执行”的最后一公里。

### 3.4 ACP MCP 前缀健壮解包（防 `not_this_turn` 误拦）

扩展 `looper/agents/tiers/manager.py` 的 `_LOOPER_TOOL_PREFIXES` 支持 `mcp__looper__`、`looper__`、`mcp:looper:`、`looper:`、`looper/`、`looper.`，避免常驻 ACP 运行时使用不同分隔符直调 MCP 工具时触发 `not_this_turn` 写工具拦截。

---

## 4. 前端交互与注意力降噪设计（`web/src/`）

1. **聊天流极简可折叠委派/任务胶囊（`WorkDelegationCapsule`）**：
   - 在 `WorkMessageRow` 中解析非流式助手消息尾部的机器回执块（委派单行 `⚡ 已转交 ...` 或 `任务已创建并启动：\n- 任务：...` / `任务已创建，还没有开始...`），将自然人话正文与机器配置彻底分离；
   - 默认折叠为**单行紧凑胶囊**（状态圆点 + 一句话标题 + 直达 `#work/<task_id>` 或 `#employee/<manager_id>` 链接 + `[详情 ▾]` 折叠按钮）；
   - 展开委派胶囊时按需懒加载 `POST /api/v1/employee_collab/list`（零全局启动请求，不影响 `test_gate_pagination_browser.py`），展示实时接单状态（`跟进拆单中` / `已派发后台任务`）及小 Leader 跨项目拉起的全部关联任务链接。
2. **平级数字员工生命周期管理（无主次分级、全员行内改名、停用员工归档与删除）**：
   - **取消主次层级标识**：数字员工不分主次，全面移除 `#employee` 左侧花名册与顶部标题栏中的「主员工」「默认主员工」「Default」标签；所有员工统一仅展示运行状态（`已启用` / `已停用` / `已归档`），头像与行内样式保持平级一致。
   - **全员一键行内改名**：在 `#employee` 顶部标题栏及左侧花名册每一行提供 `✏️` 改名按钮（含默认 `manager` 在内的全部数字员工），支持键盘回车保存、`Esc` 取消；修改 `manager` 名称时同步更新 `manager.persona.name`（若已配置），确保对话区、工作台与数字员工中心名称一致。
   - **停用员工归档/恢复与依赖转移删除**：
     - 通过 `system_settings`（`managers.archived_ids`）扩展现有 `managers.update`（`archived: bool`）与 `MANAGER_VIEW`（零新增 `/api/v1/*` `operationId`）；已停用的非内置数字员工支持一键归档并收纳至左侧花名册底部默认折叠的 `已归档 (N)` 抽屉，重新启用时自动取消归档；
     - 扩展 `managers.delete` 支持可选 `reassign_dependents: bool`（默认 `false` 保持既有 409 契约不变）；当为 `true` 时，允许对**已停用且无进行中任务**的数字员工一键软删除，原子化将其历史任务与定时计划（置停用并清空 `next_fire_at` 与 `template_key`）转移至默认数字员工名下并清理群聊绑定，历史任务与对话完整保留。
3. **组织角色心智标识**：
   - `#employee/roles` 为核心角色叠加不破坏原名检索的组织岗位标签：`manager`（前台接待与统筹）、`planner`（技术骨干）、`advisor`（资深架构师）、`worker`（研发工程师）、`reviewer`（代码评审）。

---

## 5. 边界、异常兜底与验收标准

- **无活跃小 Leader 回退**：不暴露 `looper_delegate`，默认 `manager` 按优化后的低摩擦提示词直接高置信推断已有项目并 `start=True` 建单，同时保持新建项目/目录与破坏性操作确认护栏。
- **小 Leader 停用或未就绪**：`looper_delegate` 快速失败返回明确类型化错误（`NOT_FOUND` / `CONFLICT` / `UNAVAILABLE`），秘书可告知操作者或回落直办。
- **验收标准**：
  - 后端：`tests/test_secretary_delegation.py` 覆盖单跳委派、M:N 跨双项目派单、`accepted` 留痕、零合成 user 气泡、反刷屏静默 vs 直答回传、防环/权限拒绝、ACP 前缀解包与 Planner Playbook 透传；所有既有默认关闭与异步 IO 门禁测试全绿。
  - 前端：`work-delegation-capsule.test.tsx` 与全量 Vitest、`tsc -b && vite build` 全绿，零 `dark:*` 与裸色板类；无头 Chrome `zh`/`en` + `light`/`dark` 截图 0 报错并通过独立 UX 评估器 `PASS`。
  - 可观测：每次委派在 `employee_collab_requests`（`collab_kind='handoff'`、`payload.task_ids`）与 `SOUL.md` 组装预览（`employee_role`、`+DELEGATION_CONTRACT`、`Domain leaders`）全程可查。
