# 多模型脑暴圆桌（Multi-Model Brainstorm Room）技术方案

- **状态**：实施中（P1-2）
- **目标**：提供受控、无锚定偏差的多模型并行脑暴圆桌：盲写并行提案 → 可选交叉评议与定向 `@seat` / `@all` 追问 → Moderator 结构化共识收敛 → 一键导出 ERD 文档或转为受控开发任务。

---

## 1. 背景与问题

在复杂架构设计与方案权衡阶段，单模型对话容易产生单一视角惯性；而如果在同一上下文里顺序询问多个模型，后续模型又容易受到前序回答的锚定偏差影响，失去独立思考价值。与此同时，自由多模型群聊若缺乏回合上限与预算门禁，极易演变成失控的 Token 消耗。

**多模型脑暴圆桌**将发散与收敛拆分为四个结构化阶段，同时完全遵守 **RFC 0001** 与 Looper 的治理边界：

1. **盲写并行提案（Round 1）**：2–4 个已配置的 Agent Profile 席位并行运行，每个席位仅可见议题（`topic`）与自身视角（`lens`），互不可见，杜绝锚定偏差。
2. **交叉评议（Round 2）**：各席位并行阅读所有 Round 1 提案，指出盲点、冲突假设与关键取舍。
3. **定向追问（`@seat` / `@all`）**：操作者可定向追问单个席位或全部席位，强制 `hop <= max_hops`（1–2 跳）及预算上限（默认 `$2.00`）双重防线。
4. **Moderator 共识收敛与一键出口**：由指定 Moderator Profile（未指定时默认使用 `manager` Profile）输出固定四段式结构化 Markdown（共识结论、核心分歧与取舍、推荐方案、风险与验收项），支持一键导出到项目 `docs/` 目录（防路径穿越）或一键转为受控 Looper 开发任务。

---

## 2. RFC 0001 合规性与安全边界

- **零硬编码模型/运行时/SDK**：`looper/` 内不出现任何硬编码模型名、运行时名称或直连厂商 SDK 调用；所有参会席位与 Moderator 必须严格引用 `profile_registry` 中已注册的 `profile_id`。
- **统一模型调用缝隙**：生产回合统一通过 `load_agent_settings` + `model_call.call(ChildCall(...))`（无工具隔离沙箱、`SpawnKind.ADVISOR`、映射至 `advisor` use point）发起，并登记在 `tests/fixtures/model_launch_baseline.txt`。
- **预算与循环防线**：
  - `2 <= len(seats) <= 4`，`seat_id` 唯一；
  - `1 <= max_hops <= 2`（默认 `2`），超限时明确返回 `hop_limit_reached`；
  - `0.05 <= budget_cap_usd <= 50.0`（默认 `2.0`），每次启动模型前强制校验 `spent_usd < budget_cap_usd`，超预算返回 `budget_exceeded`。
- **文件系统隔离（ERD 导出）**：绑定项目且存在 `work_dir` 时，导出路径严格限制在 `<work_dir>/docs/<safe_slug>.md`，拒绝 `..`、绝对路径、路径分隔符与符号链接逃逸（通过 `Path.resolve()` 与 `is_relative_to()` 双重校验），并以同目录临时文件 + `os.replace` 原子写入。
- **鉴权与只读边界**：所有 `brainstorm.*` 接口均为 `operator_only=True`，全部写操作登记在 `mobile_auth._READ_ONLY_DENIED_OPS` 禁止只读移动设备调用。

---

## 3. 数据模型（迁移 `2740`）

新增独立迁移模块 `looper/db/migrations/brainstorm_rooms.py`（`name = "brainstorm_rooms"`，`order = pending_order = 2740`），由迁移框架自动发现并附加至 `fresh_ddl`：

### 3.1 `brainstorm_rooms`

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `room_id` | `TEXT` | `PRIMARY KEY` | 圆桌唯一 ID（`bsr-<12hex>`） |
| `title` | `TEXT` | `NOT NULL` | 圆桌标题 |
| `topic` | `TEXT` | `NOT NULL` | 讨论议题与背景约束 |
| `project_id` | `TEXT` | 可空 | 可选关联项目 ID（用于 ERD 落盘与转任务） |
| `status` | `TEXT` | `NOT NULL DEFAULT 'draft'` | `draft` / `round1_ready` / `critiqued` / `discussing` / `completed` |
| `seats_json` | `JSONB` | `NOT NULL` | 2–4 个席位定义：`[{seat_id, label, profile_id, lens}]` |
| `moderator_profile_id` | `TEXT` | 可空 | 指定 Moderator Profile ID；为空时解析当前 `manager` 默认 Profile |
| `max_hops` | `INTEGER` | `NOT NULL DEFAULT 2` | 追问最大跳数（1–2） |
| `budget_cap_usd` | `DOUBLE PRECISION` | `NOT NULL DEFAULT 2.0` | 软预算上限（USD） |
| `spent_usd` | `DOUBLE PRECISION` | `NOT NULL DEFAULT 0.0` | 累计已消耗成本（USD） |
| `consensus_markdown` | `TEXT` | `NOT NULL DEFAULT ''` | Moderator 收敛后的结构化共识文档 |
| `converted_task_id` | `TEXT` | 可空 | 一键转任务后记录的受控任务 ID |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 最近更新时间 |

### 3.2 `brainstorm_messages`

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `message_id` | `TEXT` | `PRIMARY KEY` | 消息唯一 ID（`bsm-<12hex>`） |
| `room_id` | `TEXT` | `NOT NULL REFERENCES brainstorm_rooms(room_id) ON DELETE CASCADE` | 所属圆桌 |
| `round_no` | `INTEGER` | `NOT NULL` | 轮次编号（1=盲写提案，2=交叉评议，3+=追问/收敛） |
| `author_kind` | `TEXT` | `NOT NULL` | `seat` / `moderator` / `operator` |
| `seat_id` | `TEXT` | 可空 | 席位 ID（`author_kind='seat'` 时填充） |
| `profile_id` | `TEXT` | 可空 | 实际使用的 Agent Profile ID |
| `hop` | `INTEGER` | `NOT NULL DEFAULT 0` | 追问跳数（Round 1/2 为 0，追问依次递增） |
| `blind` | `BOOLEAN` | `NOT NULL DEFAULT FALSE` | 是否为盲写阶段消息 |
| `content` | `TEXT` | `NOT NULL` | 发言内容或失败原因 |
| `cost_usd` | `DOUBLE PRECISION` | `NOT NULL DEFAULT 0.0` | 本条发言成本 |
| `record_id` | `BIGINT` | 可空 | 关联 `llm_records.id` |
| `status` | `TEXT` | `NOT NULL DEFAULT 'completed'` | `completed` / `failed` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT NOW()` | 创建时间 |

---

## 4. 核心状态机与流程

```
draft ──(run_round1: 并行盲写)──> round1_ready
                                      │
          ┌───────────────────────────┼───────────────────────────┐
          ▼                           ▼                           ▼
   (run_critique)                  (ask: @seat/@all)        (synthesize)
          │                           │                           │
          ▼                           ▼                           ▼
      critiqued ──(ask/synthesize)─> discussing ──(synthesize)─> completed
                                                                  │
                                             ┌────────────────────┴────────────────────┐
                                             ▼                                         ▼
                                        export_erd                              convert_task
                                   (<work_dir>/docs/*.md)                   (governed Looper task)
```

### 4.1 关键细节

- **单席位失败容错**：并行 `asyncio.gather` 执行期间，单个席位超时或失败会以 `status='failed'` 记录在 `brainstorm_messages` 中，不阻断同轮其他席位结果落盘。
- **`@mention` 路由解析**：`ask_room` 支持显式 `target_seat_ids`，或自动从 `question` 中匹配 `@all`、`@<seat_id>`、`@<label>`（大小写不敏感）；未显式指定也未匹配 `@mention` 时默认广播至所有席位。
- **测试可注入性**：引擎接受可选 `turn_runner` 回调，便于单测在不拉起外部 CLI 的前提下 100% 验证盲写隔离、交叉评议上下文、跳数上限、预算拦截与共识收敛逻辑。

---

## 5. HTTP v1 API 契约

全部接口归属 `looper/agents/v1_domains/brainstorm.py`，统一 `operator_only=True`：

| Operation ID | Method & Path | Risk | ActionLevel | 说明 |
| --- | --- | --- | --- | --- |
| `brainstorm.list` | `POST /api/v1/brainstorm/list` | `read` | `inside` | 列出近期圆桌（支持按 `project_id`/`status` 筛选） |
| `brainstorm.get` | `POST /api/v1/brainstorm/get` | `read` | `inside` | 读取圆桌详情、全部轮次消息、当前跳数与剩余预算 |
| `brainstorm.create` | `POST /api/v1/brainstorm/create` | `write` | `inside` | 创建新圆桌并校验席位、Profile、跳数与预算配置 |
| `brainstorm.run_round1` | `POST /api/v1/brainstorm/run_round1` | `write` | `inside` | 并行执行 Round 1 盲写提案 |
| `brainstorm.run_critique` | `POST /api/v1/brainstorm/run_critique` | `write` | `inside` | 并行执行 Round 2 交叉评议 |
| `brainstorm.ask` | `POST /api/v1/brainstorm/ask` | `write` | `inside` | 定向 `@seat` / `@all` 追问（受 `max_hops` 与预算保护） |
| `brainstorm.synthesize` | `POST /api/v1/brainstorm/synthesize` | `write` | `inside` | 由 Moderator 收敛共识与分歧 |
| `brainstorm.export_erd` | `POST /api/v1/brainstorm/export_erd` | `write` | `machine` | 生成 ERD Markdown；绑定项目时原子写入 `<work_dir>/docs/<safe_slug>.md` |
| `brainstorm.convert_task` | `POST /api/v1/brainstorm/convert_task` | `write` | `inside` | 将共识文档一键转为受控 Looper 开发任务并记录 `converted_task_id` |

---

## 6. 前端交互设计

- **极简入口**：在 `web/src/pages/work.tsx` 的顶栏工具栏紧邻「快速组队」按钮处新增单一图标按钮（`Sparkles`，`aria-label="多模型脑暴圆桌"`，`title="多模型脑暴圆桌"`），点击打开 `<WorkBrainstormModal />`。
- **圆桌工作台（`web/src/components/work-brainstorm-modal.tsx`）**：
  - 左侧/顶部支持浏览并重新打开历史圆桌或新建圆桌；
  - 新建表单支持填写标题、议题、可选项目、动态读取 `profiles.list` 配置 2–4 个席位及视角预设（架构权衡 / 性能成本 / 风险对抗 / 极简落地）、预算上限（默认 `$2.00`）与最大追问跳数（默认 `2`）；
  - Round 1 展示并行盲写提案卡片（含 Profile 徽章、单席成本、一键复制）；
  - Round 2 提供一键 **「交叉评议」** 以及 `@seat` / `@all` 追问输入框，实时展示跳数（`0/2`）与预算（`$spent / $cap`）指示器；
  - 一键 **「收敛共识」** 渲染 Moderator 结构化共识 Markdown；
  - 一键 **「导出 ERD 文档」** 与 **「转为开发任务」**（转换后提供直接跳转至 `#work/task/<task_id>` 的链接）。

---

## 7. 验收与可观测性

- **结构化观测**：每条模型发言落盘 `cost_usd`、`record_id`（关联 `llm_records`）与 `status`，圆桌汇总 `spent_usd` 与状态迁移，故障席位可精确定位。
- **自动化验收**：
  - RFC 0001 静态门禁全绿：`tests/test_model_uses.py`、`tests/test_model_launch_ratchet.py`、`tests/test_model_use_launch_sites.py`；
  - 权限与契约门禁全绿：`tests/test_tool_levels.py`、`tests/test_api_v1_document.py`、`tests/test_schema_migration_registry.py`；
  - 功能与边界单测：`tests/test_brainstorm.py`（盲写隔离、并行执行、交叉评议、`@mention` 与 `hop_limit_reached`、预算超限、Moderator 默认 `manager` 兜底、路径穿越/符号链接逃逸拒绝、转任务回写）；
  - 前端组件与页面单测：`web/src/components/work-brainstorm-modal.test.tsx`、`web/src/pages/work.test.tsx` 及 `npm --prefix web run build`。
