# Wave 17 ERD: 数字员工中心主从列表、统一配置面板与 `SOUL.md` Prompt 组装视角 (v0)

## 1. 背景与目标

当前 `#employee`（数字员工中心 `DigitalEmployeeHubPage`）存在三个显著的产品与交互痛点：

1. **员工切换入口过弱**：数字员工列表仅收纳在页面右上角一个很小的 `<select>` 下拉框中；当用户管理多个数字员工（默认主员工 + 多个场景数字员工）时，无法一目了然地看到有哪些员工、各自的启停/运行状态、路由别名或待审批提案数量。
2. **单个数字员工的配置高度割裂**：一个数字员工的完整配置分散在 4 处页面：
   - `#employee`：Playbooks、EntityWatches、Trust Matrix、Scratchpad、Prompt Diet、War-Room、Meeting Brief、Blueprint；
   - `#settings/managers`：名称、描述、路由模式/别名/优先级、Agent Profile、系统提示词、工具权限、任务可见范围、任务模板、Skills/MCP 挂载、群聊绑定、会话清理；
   - `#settings/roles`：默认主员工（`manager`）的基座 `AgentProfile` 与角色系统提示词（`role_configs["manager"]`）；
   - `#settings/chat`：默认主员工的人设与称呼（`manager.persona`：`name` / `address` / `tone` / `notes`）。
3. **启始状态不透明**：运维与开发者无法从一个统一视角看清“这个数字员工启动新会话时，究竟被注入了哪些 Prompt 层次、各占多少字符/Token、哪些按需 Playbook 处于待命状态、在操作者私聊/共享群聊/API 客户端下又有哪些隐私层被自动隔离”。

本阶段目标：
- 在 `#employee` 落地 **主从（Master–Detail）数字员工中心**：左侧常驻可搜索/可折叠的数字员工列表（含 `+ 新建数字员工` 与 `归并` 入口），右侧中心展示所选数字员工的**全部配置**。
- 提供一等公民的 **双视角切换**：`配置中心`（内联编辑身份、人设、基座模型与系统提示词、路由与范围、任务模板、Skills/MCP、群聊绑定、职责手册、实体盯防、信任矩阵、主动治理与意图规则）与 **`Prompt 组装 (SOUL.md)` 视角**（8 层有序 Prompt 组装流水线 + 可复制/下载的 `SOUL.md` 全景文档 + 会话受众隔离模拟 + 首轮测试消息 Playbook 触发模拟 + 1-click 跳转编辑）。

---

## 2. 架构与接口设计

### 2.1 后端只读组装引擎：`looper/agents/employee_soul_assembly.py`

遵循 RFC 0001（零模型调用、零硬编码模型/供应商 ID），直接复用真实运行时组装原语（`agent_settings`、`profile_registry`、`role_configs`、`managers`、`manager_persona_context`、`manager_installs`、`playbooks`、`state_view`、`session_visibility`），提供只读入口：

```python
async def assemble_employee_soul(
    manager_id: str = "manager",
    *,
    audience: str = "operator",        # "operator" | "group" | "client"
    sample_message: str = "",          # 可选首轮测试消息，用于按需 Playbook 匹配模拟
    max_playbooks: int = 3,
    max_playbook_chars: int = 4000,
) -> dict[str, Any]
```

#### 新增 API Operation
- 路由：`POST /api/v1/digital_employees/soul_assembly`
- 权限：`ActionLevel.INSIDE`，`operator_only=True`，只读（移动端只读模式允许访问，不加入 `_READ_ONLY_DENIED_OPS`）。
- 注册表同步：
  1. `tests/operation_levels.json`
  2. `tests/test_task_drafts_db.py::test_work_mode_off_freeze`
  3. `tests/test_digital_employee_autonomy.py::test_operation_registration_and_read_only_mobile_guard`
- 错误边界：
  - `manager_id` 不存在（非 `"manager"` 且不在 `managers` 表）：返回 `404`（`ErrorCode.NOT_FOUND`）。
  - `audience` 非法：返回 `400`（`ErrorCode.INVALID`）。
  - Profile 缺失或未就绪时：不导致整个预览接口报错，记录 `profile_warning` 并保留其余层级的真实组装结果。
  - 绝不调用 `operator_profile.mark_main_holds()` 等有状态副作用函数。

#### 8 层有序组装流水线（`layers[]`）

| 序号 | `layer_id` | 所属信封 (`envelope`) | 真实数据来源 | `edit_target` |
|---|---|---|---|---|
| 1 | `runtime_profile` | `system_prompt` | `agent_settings` + `profile_registry`（L0 Profile Custom Prompt → L1 Harness） | `config:profile` |
| 2 | `core_soul` | `system_prompt` | `role_configs["manager"]`（主员工）或 `managers.system_prompt`（场景员工） | `config:prompt` |
| 3 | `contracts_scope` | `system_prompt` | `TOOLS_CONTRACT` + `SCOPE_CONTRACT` / `CLIENT_CONTRACT` / `PUBLIC_PROMPT` + `session_visibility` | `config:scope` |
| 4 | `skills_mcp` | `system_prompt` | `manager_installs`（继承 + 显式挂载的 Skills / Plugins / MCP） | `bindings:installs` |
| 5 | `persona_profile` | `turn_context` | `manager_persona_context`（`manager.persona`）+ `operator_profile` | `config:persona` |
| 6 | `initial_workspace_state` | `turn_context` | `state_view` 首轮快照摘要（可见项目、任务模板、路由概览） | `config:identity`（主员工）/ `config:templates`（场景员工） |
| 7 | `on_demand_playbooks` | `turn_context` | `playbooks`（启始待命 0 冗余；传入 `sample_message` 时按 `select_relevant_playbooks` 实时匹配） | `studio:playbooks` |
| 8 | `autonomy_posture` | `autonomy` | `entity_watches` + `trust_policies`（活跃盯防状态与 L0–L3 信任门禁边界） | `studio:watches` |

#### 受众隔离保真（`audience`）
- `operator`（操作者控制台/私聊）：完整 Harness、Profile、Core SOUL、完整 Persona（含称呼/语气/补充说明）与常驻画像摘要、完整工具与扩展契约。
- `group`（共享群聊会话）：镜像 `session_visibility` 与 `manager_persona_context.Scope.NAME` —— 仅保留名称，私密 `address`/`tone`/`notes` 与 `operator_profile` 明确标为 `omitted`（说明被共享会话隔离），并反映 `CHAT_SESSION_ALLOWLIST` + `SHARED_SPEAKERS_NOTE`。
- `client`（外部 API 客户端）：镜像 `CLIENT_ALLOWLIST` / `Scope.PERSONA_ONLY`，隔离私有 `operator_profile`，保留允许的项目/模板/工作流视图。

#### 预算与健康指标（`budget`）与 `soul_markdown`
- `budget` 返回：`system_prompt_chars`、`initial_turn_context_chars`、`triggered_playbooks_chars`、`total_initial_chars`、`estimated_tokens`、`core_soul_chars`、`recommended_soul_max_chars`（1500）、`needs_prompt_diet`（`core_soul_chars > 1500`）。
- `soul_markdown` 输出带 YAML Frontmatter 的结构化 `SOUL.md` 全景文档，支持一键复制与下载 `<employee-id>-SOUL.md`。

---

## 3. 前端信息架构与交互设计

### 3.1 主从双栏布局（`#employee`）
- **左侧数字员工列表栏（`DigitalEmployeeRosterPane`）**：
  - 桌面端常驻（`w-64 lg:w-72`），支持收起为紧凑头像轨（状态持久化到 `localStorage`）；窄屏移动端自动切换为顶部已选员工条 + 单滚动抽屉。
  - 上半区为「数字员工」列表（总数徽章、搜索筛选、`+` 新建、`归并` 入口）；下半区直接整合原设置中心的 **「角色与编排（全局）」** 分组（`角色与模型` `#employee/roles`、`工作流模板` `#employee/workflows`、`技能与 MCP` `#employee/catalog`、`主动治理与降噪` `#employee/governance`、`意图规则` `#employee/intents`），同时从左侧边栏「设置」中移除 `角色与编排`（`#settings/roles|workflows|managers|catalog` 历史深链保持兼容）。
  - 列表项展示：运行/启用状态点、名称（主员工统一规范展示为“数字员工 / Digital Employee”）、`主员工` / `#alias` / `已停用` 徽章、ID、工具/范围简述与今日花费。
- **右侧中心详情工作区**：
  - **员工头部卡片**：展示当前数字员工名称、ID、角色/状态徽章、`去工作台对话` 快捷链接，以及醒目的 **双视角切换器**：
    - `配置中心`（`Configuration`）
    - `Prompt 组装 (SOUL.md)`（`Prompt Assembly (SOUL.md)`，对应 `#employee/soul`）
  - 保留紧凑健康指标条（`Playbooks`、`Watches`、`Pending Proposals`、`DND`、`Triage`）。
  - **配置中心 L2 选项卡**：
    1. `职责与自治`（`studio`，默认 `#employee`）：顶部展示当前员工关键配置摘要卡（含一键跳往 `基础与模型` / `技能与渠道` / `SOUL.md 视角`），下方呈现待审批学习提案、Prompt Diet 瘦身向导与 `DigitalEmployeeStudio`。
    2. `基础与模型`（`config`，`#employee/config`）：内联编辑当前员工的身份、描述、路由、权限边界；主员工额外内联 **人设与称呼（`manager.persona`）** 与 **基座 Agent Profile / 核心系统提示词（`role_configs["manager"]`）**；场景员工内联 **任务模板**。
    3. `技能与渠道`（`bindings`，`#employee/bindings`）：内联 `ManagerInstalls`、`ManagerChatBindings`、`ManagerSessions` 与可折叠的清理工具。
    4. `主动治理与降噪`（`governance`，`#employee/governance`）：保留免打扰/汇总预设与事件分诊开关。
    5. `意图规则`（`intents`，`#employee/intents`）：保留确定性意图路由规则编辑器。
  - **Prompt 组装 (SOUL.md) 视角（`DigitalEmployeeSoulView`）**：
    - 子视图切换：`组装流水线` ↔ `SOUL.md 文档`（支持复制与导出 `.md`）。
    - 受众模拟器：`操作者私聊/控制台` / `共享群聊` / `API 客户端`。
    - 启始上下文预算条 + `SOUL` 瘦身健康提示（超 1500 字符时一键跳转至 `Prompt Diet`）。
    - 首轮消息触发模拟框：输入示例用户消息实时调用 `soul_assembly`，高亮命中的按需 Playbook、命中关键词与注入 SOP。
    - 8 层有序组装卡片：默认展开核心 `SOUL` 与人设层、默认折叠冗长平台契约（注意力降噪），每层均提供 `去配置` 按钮一键跳转对应编辑区块。

### 3.2 兼容性、性能与主题规范
- **零破坏 `#settings/managers`**：保留 `ManagersSection` 在 `#settings/managers` 的全部 DOM 结构与可访问标签，确保全部 6 个 `tests/test_*_manager*_browser.py` 浏览器测试零回归；仅将内部子组件（`ManagerForm`、`TemplateForm`、`TemplateRow`、`ManagerConsolidationPanel`、`ExampleManager`）导出复用于 `#employee`。
- **按需懒加载**：`soul_assembly`、`manager_persona`、`roles/list`、`agent_settings`、`manager_installs`、`manager_chat_bindings` 仅在切换到对应视角/选项卡时发起请求，不增加 `#work` 启动或 `#employee` 首屏无效请求。
- **语义主题 Token & 100% 双语**：严禁使用 `dark:*` 与原始 Tailwind 色板类（`emerald-*` / `amber-*` / `rose-*` / `slate-*` / `zinc-*`），全部使用项目语义 Token，并通过 `useWorkLocale()` 完整支持 `zh` / `en`。

---

## 4. 验收与验证标准

1. **后端单测与注册表校验**：`pytest` 覆盖 `tests/test_employee_soul_assembly.py`、`tests/test_digital_employee_autonomy.py`、`tests/test_tool_levels.py`、`tests/test_task_drafts_db.py`。
2. **前端单测与构建**：`npm --prefix web test -- --run`（含更新后的 `digital-employee-hub.test.tsx` 与新增 `digital-employee-soul-view.test.tsx`）与 `npm --prefix web run build` 全绿。
3. **独立 UX 评估门禁**：在隔离环境截取 `zh`/`en` 与 `light`/`dark` 主题下的 `#employee` 列表、配置中心及 `SOUL.md` 视角截图，由只读 `research` subagent 完成独立 UX 评审并闭环全部阻塞与可执行项。
4. **真机与热更新验证**：PR 合入后热更新本机 `127.0.0.1:8767` 服务与 `/Applications/Looper.app`，实测 `POST /api/v1/digital_employees/soul_assembly` 返回与客户端真实页面交互。
