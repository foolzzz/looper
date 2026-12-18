# RFC / ERD：下线重型 Pipeline、单 Task Room `@mention` 异步自治协作、四维协作监控与常驻专岗 Worker 架构

> **状态**：Approved & In Progress（Rev 2.1，已锁定决策 1-A / 2-A / 3-A，并明确「全员共识收敛 + Reviewer 同行质询者（非出口门卫）」机制）
> **基线版本**：`v2.15.90`（已具备亚秒级 SSE、进程内共享 HTTP MCP、空白预热池与双工 `LiveWorkerPool`）

---

## 1. 背景、痛点与量化目标

### 1.1 现状诊断
1. **Planner / Pipeline 是多 Agent 协作的主要瓶颈**：
   - 在多步骤任务中，DAG `depends_on` 强完成屏障导致 Worker 生命周期不重叠；既有房间提示暗示 *"most steps need none"* 并禁止同事直接协商调整；短命 Step 席位跑完即亡，只能只读 `consult` 无法直接修改各自归属代码；任何字段/接口小对齐都必须绕回 Planner 触发重型 `replan`。
2. **房间交付存在 4 处断层**：
   - `LiveWorkerPool.remind_seat` 仅发空壳提示 *"New room message waiting..."* 浪费额外工具轮次，且在非 steer 运行时会用 `interrupt()` 打断活跃回合；
   - `released` 状态 Live Worker 在 `room_members()` 中被标为 `OFFLINE`，被 `@` 时无法自动按 `provider_session_id` 冷唤醒，反而误升级给 Coordinator；
   - `task_interactions.py` 误读 `room_ops._room`（实为 `room_ops.room`），导致 UI 人工群聊消息无法唤醒 Live Worker；`room.py` 的 `task_view` 未合并 Live Worker 席位；
   - `ping_pong_rounds` 仅在恰好等于阈值时发一次被动 escalation，不熔断后续互刷，且不支持多人线程防环形绕过。
3. **缺少多 Agent 协作效率与效果量化监控**：
   - `LiveWorkerPool` 当前不写 `llm_records`、不写 `task_outcomes`，`LiveTurnResult` 缺少 `output_tokens` / `cost_usd` / `duration_ms`，`fast_fix_rounds` 在审批通过后被清零，难以量化协调税、有效并发度、Peer 闭环率、沟通次数与质量回归。
4. **Worker 强绑定 Task、无项目沉淀且无法工作台直聊**：
   - `live_worker_dispatches` 强绑定 `task_id NOT NULL`；`_build_session` 硬编码 `knowledge=EMPTY_KNOWLEDGE`；人类在 `live_workers.send` 中直接干预活跃任务 Worker 时不镜像写 `room_messages` 也不告知 Coordinator；缺少脱离 Task 的项目/全局常驻专岗直聊入口与临时工一键转正。

### 1.2 核心目标（KPI）
| 维度 | 基线 | 目标 |
| --- | --- | --- |
| 默认执行模式 | `planner`（重型 Pipeline + Replan） | **`employee`**（数字员工直控 + 单 Task Room `@mention` 活体自治，Pipeline 平滑下线） |
| 对等闭环率（Peer Resolution Rate） | `~0%` | **`> 70%`**（接口/类型/边界问题由 Worker 间 `@mention` 直接落地，0 次 Replan） |
| 协调税占比（Coordination Tax） | `~40% - 60%` | **`< 15%`**（同口径 Agent 时间占比，严格有界 `[0%, 100%]`） |
| 有效并发度（Effective Concurrency Ratio） | `<= 1.0` | **`1.8 ~ 3.5`**（以活跃区间并集墙钟为分母，剔除人类等待时间） |
| Mention-to-Action 响应 P50（活体/热池） | N/A | **`< 10s`**（`working` steer `< 1s`，`idle` 唤醒 `< 5s`） |
| 常驻专岗复用与模块记忆 | 每次冷启重摸代码 | 项目/全局专岗带 4 段有界模块记忆（`<= 8,000 chars`），支持工作台直聊与一键转正 |

### 1.3 已锁定方向性决策（Approved）
- **决策 1-A（定时任务全面切换 `employee`）**：所有新建与存量 `kind="agent"` 定时任务在默认 `employee` 模式下统一路由至 `coordinator_mode='employee'`，唤醒归属数字员工（`continues_schedule_session=True` 映射到 `schedule:<schedule_id>` 持久会话，否则使用 `task:web:<task_id>`）。
- **决策 2-A（Direct-Chat Worktree 安全保留与显式确认）**：空闲超时回收（`reap_expired_idle`）仅释放进程、保留 worktree 与分支（`cleanup_worktree=False`）；仅在用户显式关闭/重置直聊时检查脏文件或未合入 commit，不干净则返回 `409 Conflict`（除非显式 `force=true`）。
- **决策 3-A（双向 Reviewer 同行质询 + 全员共识收敛）**：在 `employee` 模式下，Reviewer 不再作为出口一票否决门卫（Exit Gatekeeper），而是单 Task Room 内平等的只读同行质询者（Peer Critic）；放开 `WORK <-> REVIEW` 双向 `question` / `answer`（强制 `cc_planner=True`）；任务完成以「全员席位达成一致（无运行中回合、无未解决房间质疑线程；超 3 轮分歧由 `@lead` 裁决或显式 `override_consensus=True`）」为收敛条件。

---

## 2. 总体架构与渠道/角色边界

```mermaid
flowchart TD
    IM["外部 IM 渠道 (Lark Bot / Telegram Bot)"]
    WB["白盒工作台 (Web / macOS / iOS)"]
    SEC["前台总秘书 (manager)<br/>统一接待 + 3路确定性 looper_delegate"]
    BIND["专属绑定群直达通道<br/>(绑定业务群 -> 专职数字员工)"]
    LEAD["领域数字员工 (Coordinator)<br/>每个 Task 独立 session (task:web:<task_id>)"]
    ROOM["单 Task Agent Room (1 Task = 1 作战群)<br/>自然 @mention 解析 + 活体唤醒 + 双维3轮硬熔断"]
    POOL["LiveWorkerPool (双工长生命周期席位)<br/>项目/全局常驻专岗实例 + 任务临时工"]
    SPEC["Specialist Registry & Module Memory<br/>Global Specialist / Project Resident Worker<br/>4段有界模块记忆 + RFC 0001 异步蒸馏 (CAS锁)"]
    MET["4维协作监控与体检单<br/>room_messages + live_worker_dispatches + task_outcomes + llm_records"]

    IM -->|"默认路由 (未绑定专属群)"| SEC
    IM -->|"显式群绑定"| BIND --> LEAD
    SEC -->|"简单问答秒回 / 精确委派"| LEAD
    SEC -.->|"专项小活可直派"| POOL
    WB -->|"全局找秘书"| SEC
    WB -->|"按任务盯控"| LEAD
    WB -->|"工作台直连专岗 / 任务 Worker 对话"| POOL
    LEAD <-->|"开局派活 / 红区裁决 / 终审"| ROOM
    ROOM <-->|"Wake-on-Mention (steer / queued / woken / resumed)"| POOL
    SPEC -->|"冻结注入 Charter + Module Memory + 项目 Knowledge"| POOL
    POOL -.->|"任务结束异步蒸馏 / 一键转正"| SPEC
    ROOM --> MET
    POOL --> MET
    LEAD --> MET
```

### 2.1 渠道与角色四层边界
1. **外部 IM（Lark / Telegram）默认进前台秘书**：未做专属群绑定的私聊与群聊统一进入 `manager`，由前台秘书凭借全量数字员工、活跃任务和常驻专岗目录做确定性路由；已显式绑定专职数字员工的业务群继续直达该员工，免去多跳。
2. **白盒工作台支持三层直连**：工作台可直连「前台秘书」「任意数字员工（及其 per-task 会话）」「任意项目/全局常驻专岗或活跃 Task Worker」。
3. **单 Task 内角色分工与全员共识收敛**：数字员工（`@lead`）负责开局拆解、并发派席、红区拍板与最终汇总；Worker 席位（`@backend`、`@web`、`@ios` 等）在同一个 Task Room 内靠 `@mention` 异步对齐并直接修改各自 `owned_paths`；Reviewer（`@reviewer`，默认关闭、随时热切换）作为群内平等的只读「同行质询者（Peer Critic）」持续检查 diff/测试/接口并直接 `@相关Worker` 质疑与询问；任务结束以所有参与席位达成共识（无未解决质疑线程、无运行中席位）为收敛条件。
4. **身份沉淀与执行会话解耦**：常驻专岗持久化的是「身份契约 + 4 段结构化模块记忆」，绝不跨无关任务无限续聊同一 `provider_session_id`；同 Task 内复用活体 Session 锁死 KV-Cache，跨 Task 默认开干净 Session 注入冻结记忆（仅在显式延续上次直聊且目录一致时才 `resume`）。

---

## 3. 模块 A1：平滑下线重型 Pipeline / Planner

### 3.1 运行时默认切换与既有测试夹具隔离
1. **向后兼容与零回归**：
   - 数据库 `tasks.coordinator_mode` 列保持 `DEFAULT 'planner'` 不变（兼容存量历史任务与既有数据库快照测试）；
   - 生产服务启动与未设置 `execution.default_coordinator_mode` 时，`live_workers.default_coordinator_mode()` 缺省解析为 **`"employee"`**（在既有测试夹具中默认固定为 `"planner"`，确保全量既有 Planner/Scheduler 测试零回归，同时新增专门的 `employee` 测试套件覆盖全链路）。
   - 在 `TASK_INFO` / `TASK_DETAIL`（`looper/agents/v1_domains/task_views.py`）和 `projects.task_detail()` / `projects.list_tasks_page()` 中新增可选字段 `coordinator_mode`（不加入 `required`，且不改动 `/api/v1/ops/tasks/list` 精简结构）。
2. **所有活跃建单、控制与定时执行入口完整支持 `employee` 模式**：
   - `looper_task_create` / `POST /api/v1/tasks/create` / `start_ready_task`：在默认 `employee` 模式且 `live_workers` 已挂载（且未显式传旧 `workflow` 预设）时，创建 `coordinator_mode='employee'` 任务并直接唤醒归属数字员工的 `task:web:<task_id>` 会话（不投递 `TASK_START` 给 `TaskRouter`）。
   - `QuickSquad.launch_squad`：在 `employee` 模式且 `live_workers` 可用时，直接编译为 `LiveWorkerPool.start_workers()` 并发席位（保留 `owned_paths` / `worktree_mode` 与可选评审席位）。
   - **完整控制生命周期（`stop` / `cancel` / `restart` / `start_over`）**：在 `projects.control_task()` 中对 `coordinator_mode == 'employee'` 任务走独立控制分支——
     - `stop` / `cancel`：释放该任务全部活跃 Live Workers、更新任务状态为 `stopped`/`cancelled`、写 `task_outcomes` 并触发 `scheduler.task_ended()`（不再误查 `TaskRouter` 导致 `409 task is not active`）；
     - `restart` / `start_over`：释放旧活体句柄、重置状态为 `executing` 并唤醒数字员工的 `task:web:<task_id>`（绝不误拉起 `PlannerAgent`）。
   - **定时任务 `kind="agent"`（决策 1-A）**：统一路由至 `coordinator_mode='employee'` 任务并唤醒归属数字员工（`continues_schedule_session=True` 使用 `schedule:<schedule_id>`，否则 `task:web:<task_id>`）；超时强停直接走 `employee` 停止分支；`LiveWorkerPool.finish_task()` 同步触发 `scheduler.task_ended()`。
   - **Manager 系统提示词升级**：当 `live_workers.enabled()` 为真时，指导数字员工默认使用 `looper_worker_start` / `looper_worker_send` / `looper_task_finish` + 单 Task Room 协作。
3. **前端全面下线 Pipeline 入口（保留历史只读视图）**：
   - 对 `coordinator_mode === "employee" && steps.length === 0` 隐藏 `Pipeline` Tab 与 Planner 入口；对历史 `steps.length > 0` 任务保留只读视图。

---

## 4. 模块 A2：单 Task Room `@mention` 异步自治协作协议

### 4.1 统一席位命名与首轮「群通讯录」注入（KV-Cache 安全）
- `start_workers` 支持可读席位短名（如 `backend`、`web`、`ios`、`reviewer`，兼容 `role@name` 格式），房间目标解析同时支持完整 `seat_key` 与 `role_key`。
- 在 `LiveWorkerPool.start_workers()` 所有同批席位规范化后，将 `<team_roster>` 注入 **First User Prompt** 头部（绝不写入冻结 System Prompt，不破坏 KV-Cache）。

### 4.2 自然 `@mention` 解析、现网接线修复与「内联正文 + Wake-on-Mention」
1. **解析规则与 `room_messages_answer_replies` 护栏**：
   - 从 `body` 提取 `@([A-Za-z0-9][A-Za-z0-9._@-]{0,79})`（忽略围栏代码块、行内代码与邮箱），剥离前导 `@` 并与显式 `to` 合并去重；`to` 改为可选，只要正文 `@` 了有效席位或 `@all`/`@lead`/`@coordinator` 即可投递；
   - `@lead` / `@coordinator` 别名映射到 `planner`（在 `employee` 模式下唤醒数字员工协调者）；
   - 当 `kind='answer'` 且未显式传 `reply_to` 时，自动关联发给发送方的最近一条未回答 `question.id`；若找不到对应问题则自动降级为 `kind='info'`，避免撞 `room_messages_answer_replies` CHECK 约束。
2. **修复两处现网接线缺陷**：
   - `looper/agents/v1_domains/task_interactions.py`：修复 `getattr(room_ops, "room", None)`；
   - `looper/agents/room.py`（`task_view`）：合并 `live_workers` 席位，使工作台房间视图呈现所有 Live Worker 席位。
3. **内联正文直推 + 并发安全 Wake-on-Mention**：
   - `RoomService._deliver` 调用 `live_worker_pool.deliver_room_message(task_id, seat_key, message)` **直接内联发送完整正文与 `refs`**，投递成功即推进 `room_reads` 并写入 `room_messages.first_action_at = now()`；
   - **Per-Seat 锁**：在 `LiveWorkerPool` 增加 per-`(task_id, seat_key)` `asyncio.Lock` 串行化启动与冷唤醒，杜绝并发 `@mention` 双进程拉起损坏 `provider_session_id`；
   - **防 LRU 抖动与冷唤醒限流**：`_enforce_idle_lru` 将 `task` 与 `direct_chat` 空闲槽位配额解耦（优先淘汰 `direct_chat` 与无未闭环线程的席位），并对单席位 `released` 冷唤醒设滑窗上限（5 分钟内最多 3 次，超限升级 `@lead`）；
   - **精准投递矩阵**：
     - `working`（可 steer）→ `0ms` `steer(inline_msg)`（`delivery_state='steered'`）；
     - `working`（不可 steer）→ 入 `handle.pending_prompts` 队列（`delivery_state='queued'`，严禁 `interrupt()` 强打断）；
     - `idle` → `_launch_turn_locked(handle, inline_msg)`（`delivery_state='woken'`）；
     - `released`（有 `provider_session_id` 且未超限）→ per-seat 锁保护下按 `provider_session_id` 无损 `resume` 并投递（`delivery_state='resumed'`）；
     - `failed` / 无会话 / 超限 → `delivery_state='ignored'` 并通知 `@lead`。

### 4.3 自治授权边界、Peer Critic 与全员共识、双维 3 轮硬熔断、`resolved_by` 状态机
1. **绿区 / 红区协议**：
   - **绿区（契约内 Peer 自治）**：接口字段微调、类型与错误码对齐、测试夹具/mock 对齐、跨模块联调 bug 修复 → 直接 `@对应席位` 在各自 `owned_paths` 内落地并回 commit，0 次 Replan；
   - **红区（强制升级 `@lead`）**：产品需求/验收变更、破坏性 Schema/鉴权/安全策略变更、跨 `owned_paths` 争议、或触发熔断；
   - **Reviewer 同行质询与全员共识收敛（决策 3-A）**：
     - 在 `employee` 模式下，`room.check_scope` 双向放开 `WORK <-> REVIEW` 的 `question` / `answer`（强制 `cc_planner=True`）；
     - `LiveWorkerPool` 暴露 `consensus`（`ready`, `agreed_seats`, `working_seats`, `open_concerns`），汇总所有活跃席位与房间未闭环 `question` 线程（来自任意 Work 或 Review 席位）；`finish_task(status='completed')` 要求全员无运行中回合且无未闭环 `open_concerns`（除非 `@lead` 在裁决后显式传 `override_consensus=True`）。
2. **双维 3 轮 Ping-Pong 硬熔断（在 `db_room.task_transaction(task_id)` 锁内计算）**：
   - **维度 1（任意两席位对）**：同 `thread_id` 内任意无序席位对 `(min(a,b), max(a,b))` 交替往返数超过上限（`employee` 模式默认 **3 轮 = 6 条往返**）立即熔断；
   - **维度 2（防 3 人以上环形绕过）**：同 `thread_id` 内总 peer 消息数超过 `min(12, max_rounds * max(2, distinct_peers))` 立即熔断；
   - **硬熔断动作**：标记 `delivery_state='circuit_broken'` → 硬阻断后续 peer 唤醒/steer → 写入 `kind='notice', reason='ping_pong_circuit_break'` 系统通告 → 唤醒 `@lead` 一次；仅当 `@lead` 或 Operator 在该线程裁决后解锁计数。
3. **零 LLM 的确定性 `resolved_by` 状态机**：
   - `@lead` 在线程发言裁决 → `resolved_by='coordinator'`；Operator 发言 → `resolved_by='operator'`；
   - `looper_room_post` 支持可选 `resolved: bool`；当 peer 显式传 `resolved=true` 或发出带 `reply_to` 的 `kind='answer'` 且线程未触发 `escalation`/`circuit_break` → 置 `resolved_by='peer', resolved_at=now()`；
   - `finish_task(status='completed')` 终态结算时：对仍开放的 peer 线程，若有有效 peer 回复（`answer`/`interface` 且无 escalation）结算为 `'peer'`，若仍是无人回答的悬空 `question` 则结算为 `'timed_out'`。

---

## 5. 模块 A3：四维多 Agent 协作监控与体检单（Zero-LLM-Cost）

1. **速度与并行度（Efficiency）**：`end_to_end_wall_clock_ms`、`active_wall_clock_ms`（区间并集 SQL）、`first_worker_queue_ms`、`effective_concurrency_ratio (ECR)`、同口径 `[0%, 100%]` 有界 `coordination_tax_pct`。
2. **Agent 间沟通与自治度（Collaboration Health）**：`room_message_count`、`peer_message_count`、`peer_thread_count`、`peer_resolution_rate (PRR)`、`mention_to_action_p50_ms` / `p95_ms`、`avg_thread_rounds`、`circuit_break_count`、`ignored_mention_rate`。
3. **成本、缓存与浪费（Cost & Cache Economics）**：`total_cost_usd`、`total_tokens`、`cache_hit_ratio`、`wasted_work_pct`、`wasted_cost_usd`。
4. **交付质量与人工省心度（Outcome Quality）**：`first_pass_rate`、`review_rejection_count`、`total_fast_fix_rounds`、`human_interventions`。

---

## 6. 模块 B：常驻专岗 Worker（项目/全局）+ 临时工 + 模块记忆沉淀 + 工作台直连对话

1. **三层领域模型**：`Global Specialist`（`scope='global', project_id IS NULL`）→ `Project Resident Worker`（`scope='project', project_id NOT NULL`）→ `live_worker_dispatches`（`dispatch_kind='task'|'direct_chat'`）。
2. **并发隔离与 Direct-Chat Worktree 生命周期（决策 2-A）**：只读评审员强锁 `Access.READ_ONLY`；可写专岗按 `realpath(base_work_dir)` 跨 Task 路径互斥；Direct-Chat 空闲回收保留 worktree（`cleanup_worktree=False`），显式关闭遇脏/未合入分支返回 `409 Conflict` 除非 `force=true`。
3. **4 段有界模块记忆与 RFC 0001 合规**：总上限 `<= 8,000 chars`；派单冻结 `memory_version_used` 与 `knowledge_sha256` 保护 KV-Cache；在 `model_uses.py` 注册 `specialist_memory_distill`（`role=MEMORY_RETRO, independent=True`）并双处透传 `use_id`。
4. **工作台直连对话与审计镜像**：扩展 `operator_chat.send` 支持 `live_worker` / `specialist` 目标，对活跃任务的人类直聊写入 `room_messages(sender_kind='operator', via='operator_direct')` 与 `tasks.human_interventions += 1`。

---

## 7. 数据库 Schema 迁移设计（Migration 2770：`autonomous_room_and_specialists`）

所有表级 CHECK 约束拓宽均走 `_widen_check.ddl` + `OnlineStep`，零锁表停机风险：
- `room_messages`：新增 `thread_id`、`round_no`、`delivery_state`、`first_action_at`、`resolved_by`、`resolved_at` 与索引 `idx_room_messages_thread`；在线拓宽 `sender_kind`（新增 `'operator'`）与 `via`（新增 `'operator_direct'`）。
- `task_outcomes`：在线拓宽 `stop_cause`（新增 `'employee_end'`）与 `failure_kind`（新增 `'employee_failed'`, `'workers_failed'`）。
- 新增表：`worker_specialists`、`specialist_memories`、`specialist_memory_revisions`（含 `base_version`）、`live_worker_events`。
- `live_worker_dispatches`：放开 `task_id` / `coordinator_session_key` NOT NULL；新增专岗、冻结记忆版本、租约及四维监控累加列；新增表级互斥 CHECK `live_worker_dispatches_kind_task_check` 与部分索引。
- `tasks`：新增 `human_interventions` 与 `first_worker_started_at`（保持 `coordinator_mode DEFAULT 'planner'`）。

---

## 8. 分阶段实施排期（5 个正交 Wave）

| Wave | 交付内容 | 并行关系 | 核心验收门禁 |
| --- | --- | --- | --- |
| **Wave 1** | DB 底座（Migration 2770）+ 单 Task Room `@mention` 自治 + Peer Critic / 全员共识收敛 + Pipeline 软下线后端 | 先行 | 房间/调度/控制/共识单测全绿 + 既有 Planner 测试零回归 |
| **Wave 2** | 四维协作监控指标 API + 常驻专岗注册/CRUD + 空 `task_id` 全链路适配 + 工作台直连对话与审计镜像 | Wave 1 合并后，与 Wave 3/4 并行 | 后端独立审计 + 契约单测全绿 |
| **Wave 3** | RFC 0001 模块记忆异步蒸馏服务（`specialist_memory_distill` + CAS 并发锁 + 路径校验） | 与 Wave 2/4 并行 | RFC 0001 ratchet + 并发蒸馏 CAS 单测 |
| **Wave 4** | Web 工作台 Pipeline 下线 + 四维协作看板 + `@mention` 补全与熔断徽章 + 常驻专岗直聊与记忆管理 | 与 Wave 2/3 并行 | Independent UX Evaluator 门禁 + Vitest + 浏览器护栏 |
| **Wave 5** | macOS & iOS 对齐 + 隔离真机多 Worker 自治端到端验收 + 发版升级 | Wave 1–4 合并后收口 | 真机端到端验收 + 全套 CI |
