# ERD：数字员工直任 Planner（每任务独立 Session）、常驻活 Worker 池与 0s 即时通信架构（v0）

- **状态**：待审阅确认（Tier L2/L3，分波次流水线实施）
- **目标范围**：
  - 通信与房间：`looper/agents/room.py`、`looper/agents/ops/room.py`、`looper/db/room.py`、`looper/agents/tiers/worker.py`、`looper/agents/runtimes/channel.py`
  - 双工 Chat 与 Steer 传输：`looper/agents/claude_cli.py`、`looper/agents/runtimes/codex_steer.py`、`looper/agents/runtimes/acp_resident.py`、`looper/agents/runtimes/dsh_runner.py`、`looper/agents/runtimes/pi_runner.py`、`looper/agents/runtimes/omp_steer.py`
  - 数字员工任务会话与直派引擎：`looper/agents/session_routing.py`、`looper/agents/tiers/manager.py`、`looper/agents/tiers/manager_session.py`、`looper/agents/tiers/manager_routing.py`、`looper/agents/live_workers.py`（新增）、`looper/agents/ops/live_workers.py`（新增）、`looper/agents/ops/delegate.py`、`looper/agents/ops/levels.py`
  - 数据层与 API：`looper/db/migrations/live_employee_coordinator.py`（新增）、`looper/db/live_workers.py`（新增）、`looper/db/tasks.py`、`looper/agents/v1_domains/live_workers.py`（新增）、`looper/agents/v1_domains/manager_sessions.py`、`looper/agents/mobile_auth.py`、`tests/operation_levels.json`
  - 白盒工作台前端：`web/src/pages/work.tsx`、`web/src/components/work-agent-sessions.tsx`、`web/src/components/work-delegation-capsule.tsx`、`web/src/components/live-worker-panel.tsx`（新增）、`web/src/lib/api-live-workers.ts`（新增）
- **关联文档**：
  - [Agent System Architecture](../agent-system.md)
  - [Agent 通信流程与前后台产品边界架构](../agent-communication-flow.zh-CN.md)
  - [RFC 0001: Model Uses Are Configurable](../../../rfc/0001-model-uses-are-configurable.md)
  - [内置前台秘书身份固化、后台数字员工拆分迁移与工作台对话切换器](builtin-frontdesk-secretary-and-chat-switcher-v0.zh-CN.md)

---

## 1. 背景、核心痛点与量化目标

### 1.1 现状三大瓶颈

Looper 现有的多智能体编排模型源自「无人值守、重治理流水线」设计，在高频交互式研发与协作场景下暴露出三类结构性效率瓶颈：

1. **多层串行 LLM 轮次（单任务额外消耗 +60s ~ +150s 调度开销）**：
   - 默认路径为：`用户 → L1 前台秘书 Manager（1 轮 LLM）→ L2 后台数字员工（1 轮 LLM）→ L3 专属 PlannerAgent（冷启新会话 + 1 轮 LLM 写严格 JSON DAG）→ L5 一次性 Worker → L5 Reviewer（独立冷启）→ L3 Planner 结项（1 轮 LLM）→ L1/L2 Manager Completion 汇报（1 轮 LLM）`。
   - 真正动手写代码可能仅需 30 秒，但干活前后必须串行等待 4~6 次无 Prompt Cache 共享的独立 LLM 推理，且多手转述易失真、一旦返工耗时倍增。
   - **本质冗余**：后台数字员工本身已经持有领域 `SOUL.md`、`MEMORY.md`、`Playbooks`、项目视野和常驻热会话（`ManagerSession`），却不能直接派发和管理 Worker，必须额外经过冷启的 L3 `PlannerAgent` 重复规划。
2. **一次性批处理 Step 生命周期（每次追改额外消耗 +20s ~ +60s）**：
   - `WorkerPool`（`looper/agents/tiers/worker.py`）将每个 Worker 绑定在一次性 `step` 上，走单次 `run_channel` 启动：跑前建独立 `git worktree` + 修正 venv link + 生成 MCP 配置文件；跑完立即销毁进程、吊销 `run.` token。
   - 无法在原会话原地热续跑追改，也无法在 Worker 跑偏时通过 `interrupt=True` 实时打断转向。
3. **通信层人为写死的 10s / 30s / 60s 延迟、被动注入窗口阻塞与黑箱体感**：
   - `looper/agents/room.py:66` 硬编码 `ROOM_BATCH_SECONDS = 30.0`，唤醒协调者默认空等 30 秒且定时器不可抢占；
   - `looper/agents/tiers/worker.py:774-775` 硬编码 `ADDRESSED_INTERVAL_SEC = 10.0`、`REMINDER_INTERVAL_SEC = 60.0`，点名回复会被卡 10 秒，`to=["all"]` 的 `interface` 接口变更甚至落入 60 秒广播节流；
   - `looper/agents/tiers/worker.py:2214` 要求仅在 `tools_running` 或 `waiting` 窗口才能注入，模型长文本思考或已结束时无法直达；
   - 前台秘书 `looper_delegate` 后台静默接单不推流式状态，工作台看不到正在跑的 Worker 实时现场，也无法直接插话接管。

### 1.2 量化目标

| 指标 | 当前基线（Governed Planner 链路） | 目标值（Employee Live 模式） |
| :--- | :--- | :--- |
| 发出指令 → 首个 Worker 开始执行 | 35s ~ 90s（多轮串行 LLM + worktree 冷启） | **< 3s ~ 5s**（干活前仅 1 轮 Coordinator LLM，0 额外规划轮次） |
| 点对点消息投递与唤醒延迟（Coordinator ⇄ Worker / Worker ⇄ Worker） | 10s / 30s / 60s（固定防抖与节流窗口） | **< 50ms ~ 200ms**（0s 事件直推 + 50ms 微批合并） |
| 已完成 Worker 的二轮追改启动延迟 | 30s ~ 60s（重起 Step + 重读代码） | **1s ~ 3s**（双工常驻会话热续跑，命中 Prompt Cache） |
| 同任务同职责 Worker 第 2+ 轮 Prompt Cache 命中率 | ~0%（每步新建进程、重读代码） | **≥ 80%**（固定职责席位复用 + 前缀冻结契约） |
| 运行中跑偏纠偏（`steer` / `interrupt=True`） | 需等待当前 Step 结束或整步取消重跑 | **< 1s** 实时 `steer` 投送或中断当前 turn 并注入新指令 |
| 既有 `PlannerAgent` 回归兼容性 | 既有单测与无人值守定时任务基线 | **100% 保持兼容**（双模并存，未显式切换不破坏旧默认行为） |

---

## 2. 10s / 30s / 60s 通信延迟的源码根因与 0s 直达架构改造

本节改造同时覆盖 `coordinator_mode = 'employee'` 与既有 `'planner'` 模式，作为 Wave 1 优先落地，立即消除所有人造通信等待。

### 2.1 根因 A：`ROOM_BATCH_SECONDS = 30.0` 无差别事前死等 + 不可抢占定时器

- **源码位置**：`looper/agents/room.py:66`、`looper/agents/room.py:1256-1278`
- **原初衷**：担心多个 Worker 同时发问导致 Planner 连续跑多轮 `[ROOM]` LLM。
- **原缺陷**：
  1. 即便只有 1 个 Worker 提问且 Coordinator 完全空闲，仍强行执行 `await asyncio.sleep(30.0)` 空等 30 秒；
  2. `wake_planner_after()` 首行 `if task_id in self._wakes: return` 导致一旦挂载了一个低优先级慢定时器，后续到达的紧急阻塞提问或 `ESCALATION` 无法抢占缩短等待时间。
- **0s 根治方案：边沿触发 + Turn Lock 自然合并（Edge-Triggered Turn Coalescing）**：
  1. 引入常量 `ROOM_IMMEDIATE_COALESCE_SEC = 0.05`（50ms 事件循环微批，用于吸收同一瞬间并发落库的突发消息）和 `ROOM_LOW_PRIORITY_COALESCE_SEC = 3.0`（仅用于非阻塞低优合并，不再使用 30s）。
  2. 将消息唤醒级别显式类型化为 `WakePriority`：
     - `IMMEDIATE`（50ms）：`MessageKind.QUESTION`、`MessageKind.ESCALATION`、`MessageKind.INTERFACE`、点名发送给 `planner` / `coordinator` 的消息、以及 Live Worker 的 `worker_done` / 失败通知；
     - `PASSIVE`（不主动唤醒）：非点名的纯背景 `MessageKind.INFO` / `MessageKind.ANNOUNCE`，仅记录未读并在 Coordinator 下一轮自然回合中顺带展示。
  3. **抢占与锁边沿合并机制**：
     - 在 `RoomService._wakes` 中记录 `(task, deadline, priority)`：当 `IMMEDIATE` 唤醒到达且已有更晚 deadline 的定时器时，**立即取消旧定时器并重设 50ms 触发**；
     - 当 Coordinator（`ManagerSession` 或 `PlannerAgent`）**空闲**时，50ms 后立即拿锁开始处理，**无需事前空等**；
     - 当 Coordinator **正在执行 Turn（持有 `turn_lock`）** 时，期间新落库的所有消息置 `planner_pending = TRUE`（或内存 `coordinator_inbox_dirty = True`），不额外堆积并发唤醒；在当前 Turn 结束释放 `turn_lock` 的 `finally` 边沿，一次性批量 drain 期间积压的全部待处理消息合并为下一轮 Turn——**实现「空闲时 0s 响应，高并发时自动合批零浪费」**。

### 2.2 根因 B：`ADDRESSED_INTERVAL_SEC = 10.0` 与 `REMINDER_INTERVAL_SEC = 60.0` 节流墙

- **源码位置**：`looper/agents/tiers/worker.py:774-775`、`looper/agents/tiers/worker.py:2229-2233`、`looper/agents/room.py:358-363`
- **原初衷**：防止群广播在几秒内多次调用 `channel.send` 干扰正在执行的工具流。
- **原缺陷**：
  1. Worker 收到第 1 条消息更新 `state.last_at = now` 后，10 秒内到达的第 2 条点名消息（如同伴答复、Coordinator 追问）会命中 `state.last_at + 10.0 > now`，被迫进入 `_retry_reminder` 干等 10 秒；
  2. `room.py:358-363` 的 `addressed()` 对 `audience_all = True` 恒返回 `False`，导致群内发布的 `kind == "interface"`（`to=["all"]`）接口契约变更消息在 `worker.py:2230` 落入 `REMINDER_INTERVAL_SEC = 60.0` 档位——**同伴要白等整整 60 秒才收到接口变更！**
- **0s 根治方案**：
  1. 在 `RoomDelivery`（`looper/agents/room.py:154`）增加显式布尔字段 `urgent: bool`（当批次内包含任意 `addressed=True` 的消息、任意 `kind == "interface"` 消息或直连 `looper_worker_send` 指令时为 `True`）。
  2. `WorkerPool` 推送节流重构为：
     - `DIRECT_PUSH_COALESCE_SEC = 0.05`（50ms 微批直推）：适用于所有 `delivery.urgent == True` 的直达消息与接口变更；连发多条在 50ms 内自动合并成单次 `channel.send`，既有防刷屏合并效果，又实现体感 0 延迟；
     - `BACKGROUND_REMINDER_INTERVAL_SEC = 5.0`（原 `60.0s`）：仅适用于非点名、非 `interface` 的纯背景提醒；且当新到达一条 `urgent` 消息时，**立即取消正在等待的慢速 `state.retry` 定时器并即刻 flush**。

### 2.3 根因 C：`tools_running` 被动注入窗口限制

- **源码位置**：`looper/agents/tiers/worker.py:2214`、`looper/agents/runtimes/channel.py:68-103`
- **原缺陷**：旧 `WorkerPool._flush_reminder` 仅在 `state.tools_running > 0 or state.waiting` 时才允许推送，模型正在纯文本生成或步已结束时消息无法立即触达。
- **0s 根治方案（基于双工流式 Chat + 原生 `STEER` 的四态即时路由）**：
  - **状态 1：目标 Worker 处于 `idle`（常驻保活待命）**：收到点对点消息、点名 `question` 或 `interface` 变更 → **0ms 直接调度 `LiveWorkerPool.dispatch_turn()`**，在已打开的双工 Chat 会话上立刻执行新 turn 回复或适配；
  - **状态 2：目标 Worker 处于 `working` 且 `delivery="steer"`（默认平滑直达）**：
    - 由于 Live Worker 一律优先以 **双工流式 Chat 协议** 启动（见第 4.1 节），直达消息通过底层原生 `STEER` 帧 **0ms 立刻写进活跃会话管道**（Claude Code 双工 `stream-json` stdin user frame `MID_TURN_INPUT`；Codex `app-server` JSON-RPC `turn/steer`；ACP / Runner 原生 `steer`）；
    - **解除 `RoomSteerWindow.check()`（`looper/agents/runtimes/channel.py:100-103`）对直达消息的 `tools_running` 死锁限制**：对原生支持运行中 `turn/steer` 或 `stream-json` stdin 排队的双工通道，无论此刻是否正在调工具，0ms 直接写入管道由底层 runtime 在最近安全采样点即时吸收；仅对确不支持运行中 steer 的降级通道，写入内存 `pending_inbox` 并在当前 turn 结束瞬间 **0ms 无缝拉起下一轮 `run_turn`**；
  - **状态 3：目标 Worker 处于 `working` 且 `delivery="interrupt"`（或 `interrupt=True`，紧急打断转向）**：
    - 若双工会话 `can_interrupt` 为 `True`，**0ms 调用 `await session.interrupt()`** 掐断当前错误方向的推理，待当前 turn 退出后立即将新指令作为下一轮 `run_turn` 送入；
    - 若目标 runtime 不支持中断（降级 `per_turn_fallback`），不伪造成功，将消息置入队首并在回执返回 `interrupt_status = "queued_after_turn"`；
  - **状态 4：目标 Worker 已 `released`（超过保活 TTL 已释放进程）**：
    - 若是同伴只读 `question` → 无缝复用既有只读 `ConsultService`；
    - 若是 Coordinator 或操作者发起的追改/新指令（`instruct` / `followup`）→ 读取 `live_worker_dispatches.provider_session_id` 与冻结的 `prompt_signature` 原地自动 `resume` 重连原会话继续工作。

---

## 3. 整体架构设计：数字员工直任 Planner（每任务独立 Session）

### 3.1 二层直达拓扑（对标交互式多 Agent 工作台，保留无人值守引擎）

```text
操作者（Web / Desktop / Mobile / Lark / Telegram / CLI）
  │
  ▼  [Layer 1 · Coordinator = 数字员工（ManagerAgent）]
     ├── Home Chat（key = "main" / 命名 operator session）：日常对话与总入口
     └── 每任务独立 Session（key = "task:web:<task_id>"，与 Home Chat 完全隔离）
           ├── 复用同一数字员工的 SOUL.md / MEMORY.md / Playbooks / 权限与 use_id="manager"
           ├── 0 额外规划轮次直派 1~N 个 Live Worker（支持 shared / worktree 按需隔离）
           └── 0s 接收 Worker 提问 / 阻塞 / 完工，直接回复用户或原地续聊追改
  │
  ▼  [Layer 2 · Execution = 常驻活 Worker 池（LiveWorkerPool）+ 0s AgentRoom]
     ├── Live Worker 1（seat: backend@w1，ResidentSession 常驻保活，可 interrupt / 原地续聊）
     ├── Live Worker 2（seat: frontend@w2，ResidentSession 常驻保活，与 Worker 1 0s 直连互通）
     └── 可选异步 Live Reviewer（seat: reviewer@r1，小任务默认免审；启用时全程异步影子跟审不阻塞流程，仅在任务结束前收敛把关）
```

> **向后兼容原则**：既有 `PlannerAgent`（L3 JSON DAG 编排器）**完整保留**为 `coordinator_mode = "planner"`，用于复杂多阶段无人值守流水线、历史任务恢复及全量既有单测基线；新交互式任务通过 `coordinator_mode = "employee"` 进入上述二层直达路径。

### 3.2 每任务独立 Session（`SessionKind.TASK`）与非默认数字员工多会话对齐

1. **新增 `SessionKind.TASK`**（`looper/agents/session_routing.py`）：
   - 枚举值：`SessionKind.TASK = "task"`；
   - 键格式：`task:web:<task_id>`（由 `task_session_key(task_id: str) -> SessionKey` 构造，`channel_id = "web"`，`chat = task_id`）；
   - 归入 `FULL_CAPABILITY_KINDS` 与 `always_routed()`，使其独立拥有 `ManagerSession` 实例（独立的 `turn_lock`、独立的 `ResidentSession`、独立的 `state_shown`、独立的 `manager_sessions` 持久化行与 Token/Cost 计量），绝不阻塞同一数字员工的 `main` 会话或其他任务会话；
   - 驻留进程共享全局 `session_routing.max_resident_total` LRU 上限与 `WarmStandbyPool`（ACP 秒级接管）。
2. **放开非默认数字员工的多会话能力**：
   - 解除 `looper/agents/v1_domains/manager_sessions.py:186` 中 `if agent.agent_id == DEFAULT_MANAGER_ID else []` 限制，并为 `manager_sessions.create / rename / archive / restore` 增加可选 `manager_id`（缺省为 `'manager'`，保持现有调用方 100% 兼容）；
   - `manager_sessions.list` 返回 `kind` 枚举扩展支持 `"task"`，附带 `task_id`、`task_status`、`active_worker_count` 供工作台左侧会话树直接渲染。

### 3.3 零额外规划轮次启动（Zero-Extra-Turn Dispatch）核心流程

解决「既要每任务独立 Session 隔离，又绝不能像旧 Planner 那样冷启多跑一轮规划 LLM」的核心机制：

```mermaid
sequenceDiagram
    participant U as 操作者
    participant Home as 数字员工 Home Chat (main)
    participant Svc as LiveWorkerService + DB
    participant TS as 数字员工 Task Session (task:web:T1)
    participant W1 as Live Worker 1 (backend@w1)
    participant W2 as Live Worker 2 (frontend@w2)

    U->>Home: 需求：实现接口 X 并联调前端
    Note over Home: 第 1 轮 LLM：直接拆解并调用 looper_worker_start(workers=[W1, W2])
    Home->>Svc: 原子事务：建 Task(T1, mode='employee') + 登记 Task Session(task:web:T1)
    Note over TS: 不冷启！不跑规划轮次！仅写入首条派单上下文记录
    Svc-->>W1: 0ms 并行启动 ResidentSession (复用 WarmStandbyPool)
    Svc-->>W2: 0ms 并行启动 ResidentSession
    Home-->>U: 秒回：已拉起 2 个活 Worker 并行处理（附 Task Session 与 Worker 直达链接）

    W1->>W2: looper_room_post(kind='interface', to=['frontend@w2'])
    Note over W2: 50ms 内直推至 W2（0s 延迟，无 10s/60s 节流）
    W1->>Svc: looper_worker_done(outcome='succeeded', summary=...)
    Note over W1: 进入 idle 保活态（15min TTL，Prompt Cache 保留）
    Svc-->>TS: 50ms 边沿触发首次唤醒 Task Session (task:web:T1)
    Note over TS: 携带数字员工 SOUL + Playbooks + W1/W2 状态审阅结果
    TS->>W1: (如需追改) looper_worker_send(to='backend@w1', body='补一个边界单测')
    Note over W1: 原地 1~3s 热续跑完成
    TS->>Svc: looper_task_finish(status='completed', summary=...)
    Svc-->>U: 直接推送交付总结回起源渠道/会话（零额外 Completion LLM 轮次）
```

**场景分支说明**：
- **分支 A（从 Home Chat / 飞书 / 群聊发起）**：如上图，Home Chat 1 轮直接原子创建 Task + Task Session + 拉起 1~N 个 Live Worker（干活前仅 1 轮 LLM）；
- **分支 B（用户直接进入已有 Task Session 对话）**：用户在 `task:web:<task_id>` 会话里直接跟数字员工发消息，数字员工在当前热会话里直接调 `looper_worker_start` / `looper_worker_send`（干活前同样仅 1 轮 LLM，且无任何会话切换）；
- **分支 C（前台秘书 `looper_delegate` 转交后台数字员工）**：
  - 废除后台静默黑箱：委派发起后立刻向前端推送可观测状态流（`delegating → employee_dispatching → workers_running`），胶囊默认展示实时进度与生成的 `task:web:<task_id>` / Live Worker 直达入口；
  - 严格按下方 **3.4 节三路确定性 Session 路由协议** 投递（不再一律塞进目标员工的 `main` 主会话），后台数字员工接单后直接调 `looper_worker_start` 一步进 Live Worker，彻底砍掉原 `L2 → L3 Planner` 冗余冷启轮次；
  - 当操作者通过工作台切换器直接与后台数字员工对话时，直接走分支 A/B，连 L1→L2 委派也省去。

### 3.4 前台秘书 → 数字员工三路确定性多 Session 路由协议

当后台数字员工为不同任务维护多个独立 `task:web:<task_id>` 会话时，**绝不让前台秘书去猜测底层 `session_key` 字符串**，而是以 `task_id` 作为唯一业务锚点，由服务端基于 `tasks` 表做 1:1 确定性路由：

1. **前置上下文可见性**：
   - 在 `state_view` 注入给前台秘书的 `[Looper state]` 活跃/近期任务摘要中，直接附带归属员工、状态与活 Worker 席位（如 `task-a1b2 (owner: manager-core, status: executing, workers: backend@w1, frontend@w2)`）；
   - 当前对话中由前台秘书委派产生的胶囊（`collab_id`）自动关联已分配的 `task_id` 锚点，操作者在同一对话续聊追改时天然命中同一任务。
2. **三路确定性路由规则（扩展 `looper/agents/ops/delegate.py`）**：
   - **路径 1 · 追改 / 询问已有任务（传入 `task_id`）**：服务端查 `tasks` 表读出 `(manager_id, coordinator_session_key)`（自动校验或对齐 `to_manager_id`，防跨员工发错），**跳过目标数字员工的 `main` 会话，0ms 直接投递进 `task:web:<task_id>`**；若该任务会话已归档，则自动重新激活恢复后投递；
   - **路径 2 · 交办全新独立任务（未传 `task_id`，默认 `session_mode = "new_task"`）**：服务端在 `looper_delegate` 事务内直接预分配新 `task_id`（`coordinator_mode = 'employee'`、`status = 'assigned'`）与全新独立会话 `task:web:<task_id>`，直接在该干净的新 Task Session 中唤醒目标数字员工接单并调用 `looper_worker_start` 派活——**同一数字员工同时接 N 个新任务委派时完全并行，零阻塞其 `main` 主会话、零上下文串味**；
   - **路径 3 · 跨领域纯只读咨询（`session_mode = "home"`，不立项）**：如询问某业务域负责范围或历史经验，路由至目标数字员工的 `main`（Home Chat），秒答后带数字员工署名直回起源对话。
3. **漏传 `task_id` 的防呆纠偏兜底**：
   - 若因用户表述模糊导致前台秘书漏传 `task_id`、误走 `new_task`，目标数字员工在新会话被唤醒时，其上下文中同样可见自己名下所有活跃任务与活 Worker 席位；它可直接调 `looper_worker_send(task_id=<existing>, ...)` 将追改跨任务投递给原活 Worker，并取消/关闭空预分配任务，杜绝重复拉起冲突 Worker。

---

## 4. 常驻活 Worker 池（`LiveWorkerPool`）：双工 Chat/Steer、固定职责复用与按需工作区

### 4.1 双工流式 Chat 优先启动与原生 `STEER` 即时投送（拒绝单向 CLI 退化）

**关键源码陷阱规避**：Looper 现有的 `CodexAdapter.resident_session()`、`OmpAdapter.resident_session()` 等默认返回 `PerTurnSession`（每轮重起 `codex exec` / `omp -p` 单向进程，既非长连接 Chat 模式，也不支持运行中 `turn/steer` 或 `turn/interrupt`）；而 `looper/agents/runtimes/codex_steer.py::CodexChannel` 已实现了基于 `codex app-server` 的原生双工流通道。

因此新建 `looper/agents/live_workers.py`（`LiveWorkerPool` + `LiveChatSession` 抽象）时，**强制要求优先以双工流式 Chat 协议（Duplex Streaming Chat Mode）启动每一个 Live Worker**，确保任何时刻均可通过原生 `STEER` 立刻把消息投送进运行中的会话：

| Runtime 家族 | Live Worker 启动协议（`transport_mode = "duplex_chat"`） | 运行中实时 `steer` 投送方式 | 紧急 `interrupt` 方式 | 多轮复用与冷恢复 |
| :--- | :--- | :--- | :--- | :--- |
| **Claude Code** | 长驻双工 `stream-json`（`--print --verbose --input-format stream-json --output-format stream-json --include-partial-messages --replay-user-messages`，`ResidentClaude`） | `MID_TURN_INPUT` 直接写入 stdin user JSON 帧，无需结束当前 turn 即刻折叠进推理 | `ResidentClaude.interrupt()` | 进程常驻连续 `run_turn`；淘汰后 `--resume <session_id>` |
| **Codex / Coco** | **升级 `codex_steer.py::CodexChannel` 为多轮常驻 `codex app-server` 会话**（彻底淘汰 Live Worker 下的单次 `codex exec` `PerTurnSession`） | 原生 JSON-RPC `turn/steer`（`threadId` + `expectedTurnId`），毫秒级投送并收 ACK | 原生 JSON-RPC `turn/interrupt` | 同一 `app-server` 进程与同一 `threadId` 连续发 `turn/start`；淘汰后 `thread/resume` |
| **Agy (`agy acp`)** | 长驻 `ACP v1 stdio`（`AcpResidentSession`，自动接入 `WarmStandbyPool` 毫秒级热接管） | **原生并发 `session/prompt` 运行中 `steer`（`prompt_steers = True`）**，无需发送 `session/cancel`，不打断后台工具，原地折叠进当前 turn | 原生 JSON-RPC `session/cancel` | 同一 `session_id` 连续发 `session/prompt`；淘汰后 `session/load` |
| **其他标准 ACP v1（Cursor / Grok-ACP 等）** | 长驻 `ACP v1 stdio`（`AcpResidentSession`） | 支持扩展方言时走原生 `session/steer` / `prompt_steers`；无半途 steer 能力时退回进程内软抢占（`session/cancel` + 原地立即续发 `session/prompt`，< 200ms）或 turn 尾 0ms 紧接送入 | 原生 JSON-RPC `session/cancel` | 同一 `session_id` 连续发 `session/prompt`；淘汰后 `session/load` |
| **DSH / Pi / OMP** | 优先走常驻双工 `RunnerSession` / RPC `steer` 通道（`dsh_runner`、`pi_runner`、`omp_steer`） | 原生双工 `steer` 帧并返回 `steer_applied` 确定性回执 | `RunnerSession.interrupt()` | 常驻 runner 连续 `run_turn`；淘汰后按 session id 恢复 |
| **无双工协议的自定义外部 Runtime** | 显式降级为 `per_turn + resume`（`transport_mode = "per_turn_fallback"`，不静默假装支持） | 入队 `pending_inbox`，本轮结束 0ms 立即接续下一轮 | 返回 `queued_after_turn` | 依赖 `resume_args` 跨轮续接 |

状态机如下：

```text
           looper_worker_start（同席位默认 reuse_existing=True）
                  │
                  ▼
             [ starting ] ──(启动失败)──▶ [ failed ]
                  │
                  ▼
             [ working ] ◀──(双工 steer 0ms 直推 / interrupt 打断 / idle 唤醒)──────────┐
              │       │                                                                │
   (turn 结束 /       │ (kill / 致命错误)                                               │
    worker_done)      ▼                                                                │
              │  [ stopping ] ──▶ [ failed / released ]                                │
              ▼                                                                        │
            [ idle ] ──────────────────────────────────────────────────────────────────┘
              │  ▲ (保留双工常驻进程、Frozen Prompt Cache、run. MCP Token；默认 TTL = 900s)
              │  │
   (TTL 到期 / LRU 淘汰 / looper_worker_stop(release) / looper_task_finish)
              ▼
          [ released ] ──(后续同席位派活/追改)──▶ 同 prompt_signature + provider_session_id 热 resume 回 [ working ]
```

### 4.2 固定职责席位、同任务 Session 强制复用与 Prompt Cache 前缀冻结契约

为了在同一 Task 内彻底消除重复读代码与重复冷启 Token 浪费、将第 2+ 轮 Prompt Cache 命中率推升至 **≥ 80%**，系统在架构层强制落地三项机制：

1. **职责固化（Role-Pinned Seat Charter）**：
   - 将「席位固定职责（`role_charter` + `owned_paths`）」与「本轮具体增量指令（`spec`）」严格分离。
   - 同一 Task 内按清晰职责设立稳定席位（如 `backend`、`frontend`、`qa`、`investigator`、`reviewer`），每个席位专注其固定代码域与职责，不再按零碎步骤创建一次性 `step-1` / `step-2` / `step-3` 短命进程。
2. **同任务同席位幂等强制复用（Idempotent Seat Session Reuse）**：
   - Coordinator 推进该职责的后续工作（如首轮实现 → 二轮联调改字段 → 三轮修单测/修评审意见）时，首选 `looper_worker_send(to="<seat_key>", ...)`；
   - 即便 Coordinator 再次调用 `looper_worker_start` 传入同 `task_id` 下已存在的 `seat_key`（默认 `reuse_existing: bool = True`）：
     - 若该席位处于 `idle` → **严禁新建进程**，直接把新 `spec` 作为该原会话的下一轮增量 turn 0ms 送入；
     - 若该席位处于 `working` → 直接走双工 `steer`（或 `interrupt=True`）实时投送进该活跃会话；
     - 若该席位处于 `released` → 自动凭 `provider_session_id` 以相同签名原地 `resume` 恢复原会话；
     - 仅当调用方显式传 `fresh_session=True`（例如上下文损坏需硬重置）时才销毁重开。
3. **最大化 Prompt Cache 命中率的 4 条前缀稳定铁律（Prefix-Stable Cache Contract）**：
   - **铁律 1 · System Prompt 与 Tool Schema 首轮冻结（Frozen Prefix）**：席位首次启动时一次性固化 `[基础 Worker 规范] + [静态 CLAUDE.md/AGENTS.md] + [本席位固定 Role Charter & Owned Paths] + [确定性排序的 MCP Tool Schemas]`，计算并持久化 `prompt_signature`。整个 Task 生命周期内的后续所有 turn **严禁修改 `prompt_file` 或动态增删改 MCP 工具列表**，避免触发 `stale(signature)` 导致进程重启、KV Cache 全部失效。
   - **铁律 2 · 动态信息纯增量后置（Append-Only Delta Turns）**：当前时间、新到达的 Room 消息、同伴刚提交的 commit hash、阶段追改需求一律作为末尾增量 user turn 或 `steer` 帧追加，绝不回写进 System Prompt，保证前序数万 Token（System Prompt + 已读入的源码文件 + 历史推理轨迹）100% 命中 Prefix Prompt Cache。
   - **铁律 3 · 代码域局部性亲和（Codebase Locality Affinity）**：因为 `backend` / `frontend` / `qa` 各自固定负责对应目录（`owned_paths`），首轮读进上下文的核心文件常驻其 KV Cache 中；后续任何联调与微调无需再次 `Read`/`rg` 扫库，1~3s 直接产出补丁。
   - **铁律 4 · 活跃任务保活亲和与同签名 Resume**：活跃 Task 名下的职责席位在空闲池享有高保活优先级；即便因全局内存上限触发 LRU `released`，恢复时仍使用完全一致的 `prompt_signature` 与 `provider_session_id`（`--resume` / `thread/resume` / `session/load`）接回服务端存活窗口内的远端 Prompt Cache。

### 4.3 资源保护与进程安全

1. **空闲保活上限与 LRU 淘汰**：
   - 新增系统配置 `live_workers.max_idle_total`（默认 `4`，范围 `0..16`）与 `live_workers.default_idle_ttl_seconds`（默认 `900`，范围 `60..7200`）；
   - 当新 Worker 进入 `idle` 导致全局空闲活进程数超过 `max_idle_total` 时，优先回收已完结任务或未标记 `keep_open = TRUE` 且 `idle_since` 最早的 Worker（调用 `try_stop_if_idle()` 优雅退出，状态转为 `released`，保留 `provider_session_id` 与 `prompt_signature` 以备无损 `resume`）；
   - 复用既有 `host_admission`、`cost_holds` 与 `proc_tree.end` 进程树终结保障，避免内存泄漏与孤儿进程。
2. **`interrupt` 竞态与幂等安全**：
   - 每个活 Worker 维护单调递增 `turn_seq` 与 `asyncio.Lock`（`turn_lock`）+ 内存 `pending_queue`；
   - 发起 `interrupt=True` 时记录目标 `target_turn_seq = current_turn_seq`，仅当仍在执行该 `target_turn_seq` 时触发 `await session.interrupt()`；若该 turn 在中断请求途中已自然结束，直接平滑消费队首新指令，绝不误杀下一轮刚启动的 turn。

### 4.4 按需工作区隔离（`worktree_mode: "shared" | "worktree"`）

| 模式 | 适用场景 | 目录准备开销 | 安全防护 |
| :--- | :--- | :--- | :--- |
| **`shared`（轻任务默认）** | 单 Worker 改代码、只读调研/排查、多 Worker 明确修改互不重叠目录 | **0ms**（直接使用项目 `work_dir` 或任务共享目录，跳过 `git worktree add` 与 venv editable link 全量扫描） | 支持 `owned_paths: list[str]` 显式声明文件边界；同一任务下若同时启动多个 `shared` 写 Worker 且未声明互不重叠的 `owned_paths`，API 自动拒绝或按策略自动切换为 `worktree` 防并发覆写 |
| **`worktree`** | 多 Worker 改同模块/重叠文件、高危重构、需要独立分支提 PR | 复用既有 `step_workspaces` 隔离 worktree | 每个 Worker 拥有独立分支与工作目录，通过 `git show <commit>:<path>` 与 `looper_room_post(commits=...)` 互通改动 |

### 4.5 可选节点与全程异步非阻塞 Live Reviewer（仅结项前收敛）

为彻底消除传统流水线「每步必审 + 复审失忆冷启 + Planner 传声筒」带来的重阻塞开销，新架构将 Reviewer 重构为**非必须、全程异步影子跟审、仅结项前收敛**的可选活席位：

1. **Reviewer 默认关闭、支持全局与单任务随时开关（0 评审默认开销）**：
   - 新增系统开关 `live_workers.review_enabled`（**默认 `false`**）与任务级覆写列 `tasks.review_enabled BOOLEAN`（`NULL` 继承全局默认 `false`，`TRUE`/`FALSE` 单任务即时覆写）；
   - 默认关闭态下，`looper_worker_start` 绝不自动创建 Reviewer，常规开发、只读排查、文档与配置修改由数字员工核对测试输出与 `git diff --stat` 后 0ms 直接调用 `looper_task_finish` 交付，**全程 0 Reviewer 等待**；
   - 操作者或数字员工可在工作台 Live Workers 状态栏、CLI（`loopercli live-workers set-review`）或 `POST /api/v1/live_workers/set_review` 随时一键切换**当前任务**或**全局默认**的 Review 开关：途中开启即后台挂载只读异步 `reviewer@review` 席位跟审，途中关闭即优雅释放 Reviewer 席位并解除结项等待（多模型 `ReviewPanel` 退居高危 opt-in，并解除单 runtime 环境的强制异构报错）。
2. **任务结束前全程异步影子模式（Async Non-Blocking Shadow Mode）**：
   - 启用后，`reviewer` 席位同样以双工常驻只读 `LiveChatSession` 运行在 `LiveWorkerPool` 中（`review_mode = "async"`，遵循第 4.2 节前缀冻结契约与热 Prompt Cache）；
   - **开发途中零阻塞**：每当开发 Worker 提交新 commit 或调用 `looper_worker_done` 时，系统后台异步将增量补丁（`git diff <last_reviewed_sha>..HEAD`）投送给 `reviewer` 席位跟审，**绝不阻塞开发 Worker 继续推进后续开发/联调/测试，也不阻塞数字员工协调**；
   - **增量热复审 + 去中间商 0ms 直连快修**：同一常驻 `reviewer` 席位仅审阅增量 diff（命中热 KV Cache，2~5s 出结论）。若 `verdict = "approved"`，静默推进 `last_reviewed_sha` 与 `review_verdict = "approved"`；若 `verdict = "changes_requested"`，**不绕道 Coordinator 当传声筒**，0ms 通过双工 `steer` / `send` 将结构化缺陷直接推给对应职责的 Live Worker 顺手热修，修完产生新 commit 后自动回推同一 `reviewer` 席位复核；
   - **2 轮快修熔断与防游说护栏**：内置单席位连续快修上限 `fast_fix_rounds <= 2`，超过 2 轮未收敛或遇需求/架构分歧时 0ms 升级唤醒数字员工 `task:web:<task_id>` 拍板；保留 `RoomService.check_scope` 禁止开发 Worker 主动私信游说 Reviewer 改判（仅允许 `reply_to` 回答 Reviewer 提问或提交新代码触发增量复核）。
3. **仅在任务即将结束（`looper_task_finish`）时收敛把关（Finish-Only Convergence）**：
   - 任务收尾前不设任何同步评审卡点；仅当调用 `looper_task_finish(task_id, status="completed", ...)` 时执行终态收敛检查：
     - **未启用 `reviewer` 席位（小任务免审）**：**0ms 直接完结**；
     - **已启用 `reviewer` 且异步跟审已追平最新代码并通过**（`state == "idle"`、无尾部未审 diff 且 `review_verdict == "approved"`）：**0ms 秒过完结**（评审耗时已在开发并行期异步消化）；
     - **结项瞬间仍有在途评审 / 尾部未审改动 / 未闭环缺陷**：若 `reviewer` 正在审最后一轮增量 diff（`state == "working"`）或尚有尾部未审 commit diff，系统自动触发/等待这最后一小段增量评审完成；若仍存在未解决的 `changes_requested` 阻塞项，返回待收敛状态（`finish_blocked_by_review = True` + findings 摘要），待原活 Worker 快速修复或由数字员工/操作者显式传入 `skip_pending_review = True`（留痕豁免）后完结；`status = "failed"` 时永不阻塞。

---

## 5. 数据模型与幂等 Schema 迁移（PostgreSQL）

新增幂等迁移文件 `looper/db/migrations/live_employee_coordinator.py`（注册至数据库启动迁移清单），严守只增不破坏原则：

### 5.1 `tasks` 表增量列

```sql
ALTER TABLE tasks
  ADD COLUMN IF NOT EXISTS coordinator_mode TEXT NOT NULL DEFAULT 'planner',
  ADD COLUMN IF NOT EXISTS coordinator_session_key TEXT,
  ADD COLUMN IF NOT EXISTS review_enabled BOOLEAN;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'tasks_coordinator_mode_check'
  ) THEN
    ALTER TABLE tasks
      ADD CONSTRAINT tasks_coordinator_mode_check
      CHECK (coordinator_mode IN ('planner', 'employee'));
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_tasks_coordinator_session
  ON tasks (manager_id, coordinator_session_key)
  WHERE coordinator_session_key IS NOT NULL;
```

### 5.2 新建 `live_worker_dispatches` 表

```sql
CREATE TABLE IF NOT EXISTS live_worker_dispatches (
  id                      TEXT PRIMARY KEY,
  task_id                 TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  manager_id              TEXT NOT NULL,
  coordinator_session_key TEXT NOT NULL,
  seat_key                TEXT NOT NULL,
  role_kind               TEXT NOT NULL CHECK (role_kind IN ('work', 'review')),
  role_key                TEXT NOT NULL DEFAULT 'worker',
  role_charter            TEXT NOT NULL DEFAULT '',
  title                   TEXT NOT NULL DEFAULT '',
  spec                    TEXT NOT NULL,
  profile_id              TEXT,
  worktree_mode           TEXT NOT NULL CHECK (worktree_mode IN ('shared', 'worktree')),
  work_dir                TEXT NOT NULL,
  workspace_id            TEXT,
  owned_paths             JSONB NOT NULL DEFAULT '[]'::jsonb,
  state                   TEXT NOT NULL CHECK (state IN ('starting', 'working', 'idle', 'stopping', 'released', 'failed')),
  keep_open               BOOLEAN NOT NULL DEFAULT FALSE,
  transport_mode          TEXT NOT NULL DEFAULT 'duplex_chat' CHECK (transport_mode IN ('duplex_chat', 'per_turn_fallback')),
  prompt_signature        TEXT,
  provider_session_id     TEXT,
  runtime_type            TEXT,
  turn_count              INTEGER NOT NULL DEFAULT 0,
  cached_input_tokens     BIGINT NOT NULL DEFAULT 0,
  total_input_tokens      BIGINT NOT NULL DEFAULT 0,
  last_outcome            TEXT CHECK (last_outcome IS NULL OR last_outcome IN ('succeeded', 'failed')),
  last_summary            TEXT,
  files_modified          JSONB NOT NULL DEFAULT '[]'::jsonb,
  review_mode             TEXT NOT NULL DEFAULT 'async' CHECK (review_mode IN ('async', 'on_demand')),
  review_verdict          TEXT CHECK (review_verdict IS NULL OR review_verdict IN ('pending', 'approved', 'changes_requested')),
  last_reviewed_sha       TEXT,
  fast_fix_rounds         INTEGER NOT NULL DEFAULT 0,
  idle_expires_at         TIMESTAMPTZ,
  created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_at                TIMESTAMPTZ,
  UNIQUE (task_id, seat_key)
);

CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_task
  ON live_worker_dispatches (task_id, created_at);

CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_idle_expiry
  ON live_worker_dispatches (idle_expires_at)
  WHERE state = 'idle' AND keep_open = FALSE;
```

> **Room 互通设计**：`live_worker_dispatches.seat_key`（如 `backend@w1`、`worker@w2`、`reviewer@r1`）与现有 `room_messages.sender_seat` / `audience` 完全同构；`RoomService._context()` 在 `tasks.coordinator_mode == 'employee'` 时从 `live_worker_dispatches` 推导 `members`（含 `ONLINE` / `IDLE` / `OFFLINE` 在线态），无需改动 `room_messages` 表结构即可 100% 复用现有 AgentRoom 存储、查询、防游说与 `ping_pong_rounds` 升级能力。

---

## 6. 工具契约、HTTP `/api/v1/*` 接口与 `loopercli` 原语

### 6.1 数字员工（Coordinator）工具面（`looper/agents/ops/live_workers.py`）

所有工具仅向 `operator` 授权且具备任务执行权限的数字员工暴露，权限级别按 `ActionLevel` 登记于 `looper/agents/ops/levels.py` 与 `tests/test_tool_levels.py`：

| 工具名 | ActionLevel | 核心入参 | 行为与返回值 |
| :--- | :--- | :--- | :--- |
| **`looper_worker_start`** | `INSIDE` | `task_id?`, `title?`, `project?`, `work_dir?`, `workers: [{name, role_kind?, role_key?, role_charter?, spec, worktree_mode?, owned_paths?, profile_id?, keep_open?, reuse_existing?: bool = True, fresh_session?: bool = False}]`（1~6 个并行） | 若无 `task_id`，原子新建 `coordinator_mode='employee'` 的 Task 与 `task:web:<task_id>` 会话（不冷启规划 LLM）；**同 `task_id` 同 `seat_key` 默认 `reuse_existing=True` 自动复用原会话/实时 `steer` 以最大化 Prompt Cache**（优先双工 Chat 模式启动），返回 `task_id`、`coordinator_session_key` 及每个 Worker 的 `dispatch_id`、`seat_key`、`state`、`reused`。 |
| **`looper_worker_send`** | `INSIDE` | `task_id`, `to`（`dispatch_id` / `seat_key` / `@all` / `@idle` / `@<role>`）, `body`, `kind: "instruct"\|"question"\|"answer"\|"status"`, `delivery: "steer"\|"interrupt"\|"queue" = "steer"`, `interrupt?: bool = False`, `keep_open?: bool` | **0s 直达目标 Worker**：`idle` 立即唤醒 `run_turn`；`working` 默认 `delivery="steer"` 通过双工 `stream-json` / `turn/steer` 立刻投送进活跃 turn，`interrupt=True`（或 `delivery="interrupt"`）立即打断切新指令；`released` + `instruct` 自动同签名 `resume`。返回 `delivery_mode`、`interrupt_status`、`message_id`。 |
| **`looper_worker_list`** | `INSIDE` | `task_id` | 列出任务下所有 Live Worker 的 `dispatch_id`、`seat_key`、`role_kind`、`state`、`turn_count`、`elapsed_seconds`、`idle_expires_at`、`last_summary`。 |
| **`looper_worker_read`** | `INSIDE` | `dispatch_id`, `limit?: int = 40` | 读取该 Worker 最近的流式输出轨迹、工具调用摘要与最终报告（有界裁剪，避免撑爆 Coordinator 上下文）。 |
| **`looper_worker_stop`** | `INSIDE` | `task_id`, `dispatch_id?`（缺省表示全部）, `action: "interrupt"\|"release"\|"kill"` | `interrupt` 仅停当前 turn 回到 `idle`；`release` 优雅释放进程并留存 `provider_session_id`；`kill` 强杀进程树。 |
| **`looper_task_finish`** | `INSIDE` | `task_id`, `status: "completed"\|"failed"`, `summary`, `release_workers?: bool = True`, `skip_pending_review?: bool = False` | 结束 `employee` 模式任务。`status='completed'` 且任务启用了 `role_kind='review'` 席位时执行终态收敛检查（无 Reviewer 或已追平 `HEAD` 且 `approved` 则 0ms 秒过；有在途评审或未闭环 `changes_requested` 时等待尾部增量审完或返回 `finish_blocked_by_review=True`，显式传 `skip_pending_review=True` 可豁免）；随后自动释放非 `keep_open` 空闲 Worker，并将精简交付结论直推回起源会话/渠道（**跳过二次 `[COMPLETION]` LLM 汇总轮次**）。 |
| **`looper_delegate`**（升级既有 `looper/agents/ops/delegate.py`） | `INSIDE` | `to_manager_id?`（传 `task_id` 时可由任务归属自动校验/推导）, `task_id?: str`, `session_mode?: "new_task"\|"existing_task"\|"home" = "new_task"`, `subject`, `brief`, `project_hint?`, `auto_start?: bool = True` | 前台秘书向后台数字员工发起三路确定性 Session 路由：`task_id` 直达已有 `task:web:<task_id>`；默认 `new_task` 预分配新任务与独立 Task Session 并行接单不堵 `main`；`home` 路由至 `main` 纯问答。返回 `collab_id`、`to_manager_id`、`routed_session_key`、`task_id`。 |

### 6.2 Worker 侧通信工具（复用 `looper_room_*` + `looper_worker_done`）

- 每个 Live Worker 启动时由 `RoomOps` 颁发绑定 `(task_id, seat_key, dispatch_id)` 的 `run.` Bearer Token（在 `idle` 保活期间保持有效，直到 `released` / `failed` 才吊销）：
  - **Worker ⇄ Worker 直发**：直接调用 `looper_room_post(to=["frontend@w2"], kind="question"|"answer"|"interface"|"info", body=..., files=..., commits=...)` → **50ms 内直推对方活会话**；
  - **Worker → Coordinator 提问**：调用 `looper_room_post(to=["planner"], kind="question", body=...)` → **50ms 内立即唤醒该数字员工的 `task:web:<task_id>` 会话**；
  - **阶段完工汇报**：新增 `looper_worker_done(outcome: "succeeded"|"failed", summary: str, files_modified?: list[str], verdict?: "approved"|"changes_requested", reviewed_sha?: str, target_seat?: str)`（若模型未显式调用，单轮 `run_turn` 自然结束时也自动沉淀阶段结果），立即将 Worker 切入 `idle` 保活态并 **0s 唤醒 Coordinator 的 `task:web:<task_id>` 会话**；其中 `role_kind='review'` 席位通过 `verdict` / `reviewed_sha` / `target_seat` 持久化 `review_verdict` 与 `last_reviewed_sha`，并在 `verdict='changes_requested'` 时 0ms 直接 `steer` 目标开发 Worker 快修。

### 6.3 HTTP `/api/v1/*` 接口与 `loopercli`（零全局启动请求）

新增 `looper/agents/v1_domains/live_workers.py`，所有操作均需同步登记至 `tests/operation_levels.json`、`looper/agents/mobile_auth.py`（写操作加入 `_READ_ONLY_DENIED_OPS`）及 `tests/test_api_v1_document.py`：

| `operationId` | HTTP 路径 | Risk / Level | 权限 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `live_workers.list` | `POST /api/v1/live_workers/list` | `read` / `INSIDE` | `operator_only=True` | 按 `task_id` 懒加载活 Worker 列表 |
| `live_workers.read` | `POST /api/v1/live_workers/read` | `read` / `INSIDE` | `operator_only=True` | 读取单个活 Worker 的实时/历史轨迹 |
| `live_workers.start` | `POST /api/v1/live_workers/start` | `write` / `INSIDE` | `operator_only=True` | 操作者直接从 UI/CLI 拉起活 Worker |
| `live_workers.send` | `POST /api/v1/live_workers/send` | `write` / `INSIDE` | `operator_only=True` | 操作者直接向任意活 Worker 发消息、追改或 `interrupt=True` 打断 |
| `live_workers.stop` | `POST /api/v1/live_workers/stop` | `write` / `INSIDE` | `operator_only=True` | 停止、打断或释放活 Worker |
| `live_workers.set_review` | `POST /api/v1/live_workers/set_review` | `write` / `INSIDE` | `operator_only=True` | 实时切换单任务或全局默认异步 Review 开关（默认关闭） |

同步扩展既有 `manager_sessions.create / rename / archive / restore` 支持可选 `manager_id` 字段（默认 `'manager'`），并由 `loopercli` 自动暴露 `loopercli live-workers list|start|send|read|stop`。

---

## 7. 白盒工作台交互设计（去黑箱 + 实时流 + 人工随时接管）

严格遵循 `docs/design.md` UI 规范与 Independent UX Evaluator 门禁要求（L1/L2 导航清晰、默认折叠降噪、`zh`/`en` 与明暗主题一致）：

1. **Work 工作台左侧：数字员工 → 任务会话 → Live Workers 三级轻量展开树**：
   - 选中任意数字员工（前台秘书或后台数字员工）后，左侧展示：
     - `主会话（Home Chat）` + 命名会话；
     - `进行中任务会话`（`task:web:<task_id>`，附任务标题与状态圆点）；
     - 展开某条任务会话时（按需懒加载 `live_workers.list`），紧贴其下方缩进展示该任务挂载的活 Worker 列表（如 `backend@w1 · 工作中` / `frontend@w2 · 待命中 14m`）。
2. **右侧双视角白盒协同面板**：
   - **选中任务会话**：直接与负责该任务的数字员工对话，顶栏显示活跃 Worker 状态胶囊条（一键切换查看各 Worker 或一键释放全部空闲 Worker）；
   - **选中某个 Live Worker（`LiveWorkerPanel`）**：实时流式展示该 Worker 的思考、工具调用、修改文件列表与 Room 往来消息；底部提供操作者直连输入框 + **`[发送 / 追改]`** 与 **`[⚡ 打断并转向]`** 按钮，支持用户像在交互式 IDE 里一样随时亲自纠偏。
3. **前台秘书委派胶囊透明化（`WorkDelegationCapsule`）**：
   - 后台数字员工接单后实时推送 `delegation.progress` 状态事件（`接单中 → 已启动 N 个 Worker`），胶囊内直接给出跳转 `task:web:<task_id>` 与查看活 Worker 的快捷按钮，彻底告别静默黑箱。
4. **Browser Stand-in Guard 合规承诺**：
   - 不在应用冷启动或全局导航 shell 层发起任何 `live_workers.*` 请求；全部由用户点击展开任务或打开 Worker 面板时按需触发，保证 `tests/test_gate_pagination_browser.py` 与 `Installed runtime tests` 持续全绿。

---

## 8. RFC 0001 合规核查、安全边界与异常兜底

### 8.1 RFC 0001 9 项 Checklist 核查

| Checklist 项 | 本方案合规实现 |
| :--- | :--- |
| **Registered** | **零新增未注册模型调用点**：`task:web:<task_id>` 复用已注册 `manager` use point；Live Worker 复用 `worker`；按需评审复用 `reviewer`；离线只读咨询复用 `consult`。 |
| **Categorized / Switchable / Visible in UI** | 全部复用既有 built-in use points，天然支持 **Settings → Model uses** 与 `model_uses.set/clear` 及 `claude`/`deepseek`/`gemini` 模式切换，无需改动 `model-uses.registry.generated.ts`。 |
| **No hardcoding or bypass** | 所有 `LiveWorkerPool` / `LiveChatSession` 启动（含 `ClaudeCodeAdapter` 双工 `stream-json`、`CodexChannel` 多轮 `codex app-server`、`AcpResidentSession`）均经 `agent_settings.resolve` → `Launch(use_id=...)` 与 `looper/agents/runtimes/` 内部适配器方法封装，遵守 `tests/test_model_use_launch_sites.py` 对 `steer_command` / `resident_command` 的模块边界约束，严禁硬编码模型名或直调 provider SDK。 |
| **No silent fallback** | `interrupt` 不支持时显式返回 `queued_after_turn`；跨 runtime/provider 降级严格受 `model_uses.cross_runtime_fallback` 门禁管控。 |
| **Defaults preserved** | 新增行为开关 `execution.default_coordinator_mode`（`planner` \| `employee`），**未配置安装与既有测试默认保留 `'planner'`**，零回归漂移；支持在设置页或员工配置中一键将交互任务默认设为 `'employee'`。 |
| **Tests updated** | 同步通过 `tests/test_model_uses.py`、`tests/test_model_launch_ratchet.py`、`tests/test_model_use_launch_sites.py`。 |

### 8.2 可靠性与并发边界兜底

1. **服务重启恢复**：服务重启启动时扫描 `live_worker_dispatches` 中 `state IN ('starting', 'working', 'idle')` 的行：若无常驻句柄接管，`working`/`starting` 标记为 `idle`（附中断提示，尊重 `worker.interrupted_hint.enabled`）或 `released`（保留 `provider_session_id`），待下次收到指令或用户恢复时自动 `resume`，不遗留僵尸状态。
2. **防游说与死循环护栏保留**：
   - 当数字员工按需拉起 `role_kind = 'review'` 的 Live Reviewer 时，`RoomService.check_scope` 继续强制拦截 Work Worker 主动私信 Reviewer（仅允许 `reply_to` 回答 Reviewer 提问）；
   - 两个 Live Worker 之间若来回通信达到 `room_ping_pong_rounds`，`RoomService` **0s 立即升级**唤醒数字员工的 `task:web:<task_id>` 会话裁决；
   - 保留单任务消息上限与速率限制（放宽单分钟合理交互阈值，防止恶意/异常死循环打爆上下文）。
3. **共享工作区并发写冲突保护**：同一 `task_id` 下并行启动 ≥ 2 个 `worktree_mode = 'shared'` 的写 Worker 时，要求传入互斥的 `owned_paths`；若路径存在父子前缀重叠，自动拒绝并返回清晰错误提示（或由调用方指定 `worktree_mode = 'worktree'`）。
4. **成本与预算锁**：Live Worker 每次 `run_turn` 复用既有 `cost_guard` / `cost_holds` 预算检查，超出任务/日预算时安全停在 `idle` 并 0s 通知 Coordinator 与操作者。

---

## 9. 分波次并行交付路线图与验收标准

按文件所有权正交拆分为 3 个独立可合入、可独立回滚的 PR 波次：

| 波次 | 主题与核心文件 | 验收标准与验证方式 |
| :--- | :--- | :--- |
| **Wave 1（P0 · 通信 0s 直达）** | `looper/agents/room.py`、`looper/agents/tiers/worker.py`：边沿触发 50ms 唤醒（替换 30s 死等 + 支持高优抢占）、点名与 `interface` 0s 直推（替换 10s/60s 节流 wall） | 新增确定性单测验证：`question`/`escalation`/`interface` 唤醒延迟 < 200ms；高优消息可抢占慢定时器；并发 5 条消息在持有 `turn_lock` 时自动合并为 1 轮；全量 `tests/test_room*.py` 与 `tests/test_worker*.py` 全绿。 |
| **Wave 2（P0 · 数字员工直任 Planner + 双工活 Worker 池）** | `looper/db/migrations/live_employee_coordinator.py`、`looper/db/live_workers.py`、`looper/agents/session_routing.py`、`looper/agents/live_workers.py`、`looper/agents/runtimes/codex_steer.py`、`looper/agents/runtimes/channel.py`、`looper/agents/ops/live_workers.py`、`looper/agents/ops/delegate.py`、`looper/agents/tiers/manager.py`、`looper/agents/v1_domains/live_workers.py`、`looper/agents/v1_domains/manager_sessions.py` | ① PG 集成测试验证 `looper_worker_start` 原子建 Task + `SessionKind.TASK` 且 0 规划轮次直派；② 验证 `looper_delegate` 三路路由（`task_id` 直达已有 Task Session、默认 `new_task` 并行开独立 Task Session 不阻塞目标员工 `main`、`home` 路由至 `main` 直答，及漏传 `task_id` 跨任务投递兜底）；③ 验证 Claude `stream-json` 与 Codex `app-server` 双工模式下运行中 `steer` 毫秒级投送回执与 `interrupt=True` 实时打断；④ 验证同任务同 `seat_key` 连续多阶段派活 100% 复用同一 `provider_session_id` 且 `prompt_signature` 零漂移（以及 LRU 释放后同签名 `resume`）；⑤ 验证可选与异步非阻塞 Live Reviewer（小任务无 Reviewer 时 0ms `looper_task_finish`；启用 Reviewer 时开发途中异步增量跟审不阻塞 Worker 推进，复用同一 Reviewer `provider_session_id`，`changes_requested` 0ms 直推原活 Worker 快修且 `> 2` 轮熔断升级 Coordinator，仅在 `looper_task_finish(status='completed')` 执行终态收敛门禁）；⑥ 验证 Worker ⇄ Worker 0s 直连与 `looper_task_finish` 零二次 Completion 汇报；⑦ RFC 0001 三件套测试、`test_tool_levels.py`、`test_api_v1_document.py` 全绿；⑧ 隔离端口 + 临时 DB 跑通真实 `looper serve` 端到端压测。 |
| **Wave 3（P1 · 白盒工作台与透明委派 UI）** | `web/src/components/work-agent-sessions.tsx`、`web/src/components/live-worker-panel.tsx`、`web/src/components/work-delegation-capsule.tsx`、`web/src/pages/work.tsx`、`web/src/lib/api-live-workers.ts` | ① Vitest 全量单测 + `vite build` + `oxlint` 全绿；② `tests/test_gate_pagination_browser.py` 全绿；③ 无头浏览器 `zh`/`en` + `light`/`dark` 实拍截图验证左侧任务会话树、Live Worker 实时流与直接插话/打断按钮；④ 通过 Independent UX Evaluator 门禁 `PASS`。 |

### 关键可观测性与压测指标（上线前必验）
- `live_dispatch_first_worker_start_ms`（P50 / P95）：目标 P95 < 5,000ms；
- `room_direct_delivery_latency_ms` / `live_worker_steer_delivery_latency_ms`（消息入库 → 双工 `steer` / 唤醒投送的 P50 / P99）：目标 P99 < 250ms；
- `live_worker_prompt_cache_hit_ratio`（同一任务同席位第 2+ 轮 `cached_input_tokens / total_input_tokens`）：目标 **≥ 80%**；
- `live_worker_followup_reuse_rate`（二轮追改命中常驻 `idle` 或同席位复用比例）与 `live_worker_interrupt_outcome_counts`（`interrupted` / `queued_after_turn` / `already_idle`）；
- `live_reviewer_finish_wait_ms`（调用 `looper_task_finish` 时的异步评审收敛等待耗时；异步已追平时目标 P50 < 50ms）。
