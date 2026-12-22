# ERD：Session 级智能路由、可纠错路由胶囊与有界 Bot 二次转交（v1）

- **状态**：已确认实施（Approved）
- **关联文档**：[session-first-bot-workers-v1.zh-CN.md](./session-first-bot-workers-v1.zh-CN.md)
- **分支与隔离目录**：`codex/session-routing-and-reroute`

## 1. 背景与目标

在 Session-First 架构落地后，用户既可以直接与内置默认协调者 **`秘书`（`manager`）** 对话，也可以直接进入任意领域 **`Bot`** 的 **`Session`**。但现有派发工具（`looper/agents/ops/delegate.py`）存在三处核心瓶颈：

1. **单跳硬锁**：仅允许 `manager`（秘书）发起单跳派发（`hop_depth = 0`），下游 Bot 收到议题后发现越界或需要另一领域 Bot 接棒时无法二次路由；
2. **缺少 Session 级定位**：仅按粗粒度 `to_manager_id` 派发，无法精准区分「追加续聊目标 Bot 已有的活跃 Session」还是「在目标 Bot 下新建 Workspace Session」；
3. **缺少路由纠错闭环**：路由误判后，用户无法在消息流中一键撤回/改派，也无法在任意 Session 顶栏将整个活着的 Session 过户给正确的 Bot，更无法将人工纠错沉淀为长期路由记忆。

本方案实现三大目标：
- **`秘书 → <Bot, Session>` 精准两级路由**：结合确定性规则与轻量 **Active Session Directory**，实现高置信度直派 + 低置信度内联消歧；
- **`Bot Session` 有界二次路由与协办**：支持 `looper_route_session`（主权转交 `transfer`，上限 `max_hops = 2` + `visited_sessions` 环路硬校验）与 `looper_session_consult`（协办求助不交出主权）；
- **事前/事中/事后三道纠错闭环**：内联 **Route Capsule（`[打开会话] [改派 ▾] [撤回]`）**、Session 顶栏 **Bot 归属过户（保留完整可视历史 + 结构化 Handoff Brief 跨 Runtime 无损交接）**，以及纠错反馈自动接入学习提案飞轮。

## 2. 数据结构与迁移（Migration `2790`）

新增 `looper/db/migrations/session_routing_events.py`（`order = pending_order = online_order = 2790`）创建 `session_route_events` 表：

- `id TEXT PRIMARY KEY`（`sre-<16hex>`）
- `source_bot_id TEXT NOT NULL`、`source_session_key TEXT NOT NULL`、`source_message_id TEXT`
- `from_bot_id TEXT NOT NULL`、`to_bot_id TEXT NOT NULL`
- `target_session_key TEXT NOT NULL`、`target_mode TEXT NOT NULL CHECK (target_mode IN ('existing_session', 'new_session'))`
- `route_kind TEXT NOT NULL CHECK (route_kind IN ('auto_route', 'transfer', 'consult', 'manual_reroute', 'reassigned', 'recalled'))`
- `confidence DOUBLE PRECISION`
- `hop_depth INTEGER NOT NULL DEFAULT 1 CHECK (hop_depth BETWEEN 0 AND 3)`
- `visited_sessions JSONB NOT NULL DEFAULT '[]'::jsonb`
- `project_id TEXT REFERENCES projects(id) ON DELETE SET NULL`
- `subject TEXT NOT NULL DEFAULT ''`、`brief TEXT NOT NULL DEFAULT ''`、`handoff_summary TEXT`
- `candidates JSONB NOT NULL DEFAULT '[]'::jsonb`
- `state TEXT NOT NULL DEFAULT 'routed' CHECK (state IN ('proposed', 'routed', 'rerouted', 'recalled', 'needs_you'))`
- `rerouted_to_event_id TEXT REFERENCES session_route_events(id) ON DELETE SET NULL`
- `correlation_id TEXT`、`created_at TIMESTAMPTZ NOT NULL DEFAULT now()`、`updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`

所有新增 CHECK 约束采用 `NOT VALID` + `OnlineStep` 在线校验，不阻塞生产表读写。

## 3. 核心接口与协调者工具

### 3.1 动态协调者工具（不修改静态 `MANAGER_TOOLS`）
通过 `ops/service.py::_with_delegation_tools` 为 `秘书` 与活跃领域 Bot 动态挂载：
1. **`looper_route_session`**：
   - 支持 `mode="dispatch"`（高置信度直派）与 `mode="propose"`（低置信度 `< 0.65` 或多目标歧义时只生成提案不盲派）；
   - 读取入站 `envelope.metadata` 的 `hop_depth` 与 `visited_sessions`：若 `next_hop > 2` 或目标已在 `visited_sessions` 中，拒绝自动循环，落库 `state='needs_you'` 并输出 `[ROUTE_PROPOSAL #<id>]` 交由用户一键拍板；
   - `target_session_key == "new"` 时在目标 Bot 下新建 `workspace:web:ws-<32hex>` Session（附带可选 `project_id`）；指定已有 `session_key` 时自动恢复（若已归档）并追加续聊；
   - 在 `turn.blocks` 追加结构化 `[ROUTE_CAPSULE #<id>]{json}`，供前端直接渲染交互胶囊。
2. **`looper_session_consult`**：基于 `employee_collab` (`CollabKind.CONSULT`) 向另一 Bot 发起协办咨询，主会话仍归当前 Bot 所有。
3. **Active Session Directory 注入**：在 `秘书` 的每轮上下文中紧随 `Domain leaders:` 注入跨 Bot 活跃 Session 摘要（每个 Bot 最多 4 条、总量上限 24 条），使 LLM 路由可准确命中在办会话。

### 3.2 Operator HTTP v1 接口（`looper/agents/v1_domains/session_routing_ops.py`）
全部登记在 `tests/operation_levels.json`（`"inside"`）与 `tests/test_task_drafts_db.py::test_work_mode_off_freeze`：
- `POST /api/v1/session_routing/events_list`（`session_routing.events_list`）
- `POST /api/v1/session_routing/reroute`（`session_routing.reroute`）：中断误派目标当前未完成轮次 → 标记原事件 `rerouted` → 携原始消息与 Handoff Brief 派往新 `<Bot, Session>` → 记录路由纠错学习样本
- `POST /api/v1/session_routing/recall`（`session_routing.recall`）：撤回误派并标记 `recalled`
- `POST /api/v1/session_routing/reassign_bot`（`session_routing.reassign_bot`）：将活着的 Session 从 Bot A 过户到 Bot B，保留完整 `chat_messages` 可视记录，清空底层 `provider session_id` 并写入结构化 `pending_handoff` 摘要（跨 Runtime/Model Profile 无损交接）
- `POST /api/v1/session_routing/confirm_proposal`（`session_routing.confirm_proposal`）：一键执行低置信度消歧提案卡片中的所选目标

## 4. 前端交互与纠错闭环

- **Route Capsule & Proposal Card（`web/src/components/work-route-capsule.tsx`）**：解析消息流中的 `[ROUTE_CAPSULE]` / `[ROUTE_PROPOSAL]` 块，渲染 `[打开会话]`、`[改派 ▾]`（内联选择目标 Bot + 已有/新建 Session）、`[撤回]` 以及一键消歧选项按钮；
- **Session 顶栏 Bot 归属切换器（`SessionBotOwnerPicker`）**：挂载于 `session-project-picker.tsx` 中紧邻 `#Project` 选择器，支持在任意 Session 顶栏一键过户归属 Bot，无需修改 `work.tsx`；
- **全主题与双语兼容**：全部使用 `@theme` 语义令牌（`bg-success` / `bg-warning` / `text-destructive`）、`zh`/`en` 双语、可关闭/可重试错误提示与 `pointer-coarse:min-h-11` 触控热区。

## 5. 边界、异常兜底与验收标准

- **防环与超跳**：`hop_depth > 2` 或 `target in visited_sessions` 强制降级为 `needs_you` 提案，绝不产生 Bot 间无限乒乓；
- **跨 Runtime 过户**：过户时强制置空 `manager_sessions.session_id` 并填充 `pending_handoff`，避免 Claude session ID 被错误透传给 Grok/Codex 等不同运行时；
- **验收**：独立 PG18 集成测试全绿（迁移 `2790`、高置信度直派、低置信度提案、2 跳允许 / 3 跳与环路拦截、`reroute`、`recall`、`reassign_bot` 历史保留与 Handoff 注入）；前端 Vitest + `tsc -b && vite build` 零错误；独立只读 UX Evaluator 审计 P0/P1 清零。
