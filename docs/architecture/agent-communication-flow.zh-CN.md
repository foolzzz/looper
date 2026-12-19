# Looper Agent 通信流程与前后台产品边界架构

本文基于 Looper 当前实现（`v2.15.89` – `v2.15.92`），系统回答两个核心架构问题：

1. **Agent 的端到端通信流程是什么？** 消息从 Web / Desktop / iOS / Lark / Telegram / CLI 进入前台总秘书或数字员工之后，如何在内存总线、PostgreSQL 状态表、数字员工直控协调层、单 Task Room `@mention` 自治执行池与异步观测/蒸馏消费者之间传递、协作与回传？
2. **前台总秘书、数字员工协调者、常驻专岗与后台任务的工程边界是什么？** 默认 `employee` 模式与已下线的 Legacy `planner` Pipeline 分别承担什么职责、通过什么契约解耦？

> 英文总览、各子系统细则与最新 RFC 索引见 [Agent System Architecture](agent-system.md)。

---

## 1. 核心分层心智模型（前台总秘书 → 数字员工直控协调 → 单 Task Room `@mention` 自治与常驻专岗）

Looper 在生产环境默认采用 **`coordinator_mode = "employee"`**（`live_workers.default_coordinator_mode() == "employee"`），将早期的「前台 → 域 Leader → 冷启 `PlannerAgent` 写 JSON DAG → 一次性 Step Worker → 串行 Reviewer」五层重流水线，收束为**「前台总秘书（Front-Desk Executive Secretary）+ 数字员工每任务独立协调会话（Digital Employee Coordinator）+ 活体双工执行池与单 Task Room `@mention` 自治协作（`LiveWorkerPool` + Resident Specialists）+ 零轮询 SSE 与旁路观测层」**的极速直达组织架构：

- **默认无额外规划轮次**：任务创建、启动、`QuickSquad` 与 `kind="agent"` 定时任务直接唤醒归属数字员工的 `task:web:<task_id>`（或 `schedule:<schedule_id>`）独立会话，零冷启 `PlannerAgent` 中间层，直接拉起可复用双工 Chat/Steer Worker 席位并发施工。
- **单房间 `@mention` 异步自治 + 全员共识**：同一任务的所有 Worker 与可选只读 Peer Critic Reviewer 共享一个 Task Room（`room_messages`），通过自然 `@mention` 0s 事件驱动互相唤醒协作，内置双维 3 轮乒乓硬熔断与全员共识收敛（`LiveWorkerPool.consensus_status` / `looper_task_finish`）。
- **Legacy Pipeline 平滑下线（Sunset）**：原有的 `TaskRouter → PlannerAgent → task_plans / task_steps` 仅保留作为兼容路径（显式 `workflow` 预设、历史任务只读 `PipelineTab` 查看，或 `LOOPER_DEFAULT_COORDINATOR_MODE=planner` 隔离测试夹具）；无 workflow 绑定的遗留 `planner` 任务在执行 `restart` / `start_over` 时自动平滑切换至 `employee` 模式。

### 1.1 分层岗位职责与边界对照表

| 架构层次 / 岗位对标 | 工作台 / 产品入口 | 核心后端组件 | 核心持久化表 | 职责边界 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 前台总秘书**（Front Desk · Executive Secretary） | `Work 工作台 → 会话`、`User Gates`、Lark Bot / CLI、Telegram Bot、Desktop / iOS / CLI | `WebChannelAdapter`、`Lark`（CardKit v1 流式 + `SingleCardReply` 回退）、`Telegram`（`TelegramStreamTracker` + `TelegramTypingTracker`）、`SQLiteInbox`（`WAL + NORMAL`）、`chat_routing`（Global Router R0–R4）、默认 `ManagerAgent`（`manager`）、`SessionRouter`、`MidTurnInputs`、`ops/delegate.py`（三路确定性 `looper_delegate`）、`GateCourier` | `chat_messages`、`chat_threads`、`agent_sessions`、`manager_sessions`、`operator_sessions`、`channel_configs`、`routing_rules`、`employee_collab_requests`、`channel_outbox`、`proactive_deliveries` | 面向操作者的唯一默认接待入口。Cut 1（T+0ms）即时确认覆盖 Web / Lark / Telegram；只读查证/状态/记忆当场直答；专业业务域需求通过 `looper_delegate` 单跳三路确定性转交（已有 `task_id` 直达、`new_task` 预建独立任务会话、`home` 只读咨询），聊天流以 `WorkDelegationCapsule` 轻量呈现；**不直接改业务仓库代码**。 |
| **L2 数字员工协调者**（Digital Employee Coordinator · `employee` 默认模式） | `数字员工中心 (#employee)`、`Work 工作台 → 任务会话`、专属绑定群直达通道 | 领域 `ManagerAgent`（`manager-<domain>` 或 `manager`）、每任务独立 `SessionKind.TASK`（`task:web:<task_id>` / `schedule:<schedule_id>`）、`ops/live_workers.py`（`looper_worker_*`、`looper_task_finish`、`looper_specialist_list`）、`entity_watch_poller.py`、`trust_graduation.py` | `managers`、`manager_playbooks`、`entity_watches`、`tasks`（`coordinator_mode='employee'`、`coordinator_session_key`、`review_enabled`）、`task_requirement_versions`、`task_journal`、`task_user_gates` | 持有领域 `SOUL.md`、`MEMORY.md`、按需 `Playbooks` 与 `EntityWatch`，与 `Project` M:N 解耦。在隔离的每任务会话中零额外规划轮次直接调 `looper_worker_start` / `looper_worker_send` 并发派席；只在开局拆解、红区/熔断裁决与 `looper_task_finish` 终态收敛时介入，**不阻塞 `main` 主会话，也不直接调外部 IM 发送 API**。 |
| **L3 活体执行池、单 Task Room 与常驻专岗**（`LiveWorkerPool` + Autonomous Room + Resident Specialists） | 任务详情页（Live Workers / Room / Diff / Files / Terminal / 4D 评分卡）、工作台常驻专岗直聊 | `LiveWorkerPool`（`looper/agents/live_workers.py`）、`RoomService`（`looper/agents/room.py`）、`WarmAcpPool`（Option-A 空白预热池）、`http_mcp.py`（进程内 Streamable HTTP MCP）、`CodexSharedServerPool`、`task_changes.py`（批量 Diff + `GitCatFileBatchPool`）、`task_workspaces.py`（3 层 worktree 加速 + `<1ms` O(1) Trash Rename）、`host_admission`、`cost_holds` | `live_worker_dispatches`、`live_worker_events`、`room_messages`（含 `thread_id` / `round_no` / `delivery_state` / `first_action_at` / `resolved_by`）、`room_reads`、`room_consults`、`worker_specialists`、`specialist_memories`、`specialist_memory_revisions`、`task_worktrees`、`llm_records`、`cost_holds` | 以双工流式 Chat/Steer 模式长驻复用席位（冻结 `v=3` 前缀签名保护 KV Cache）。单房间内通过自然 `@mention` 0s 事件驱动互相唤醒对齐绿区契约；3 轮乒乓硬熔断防死循环；Reviewer 默认关闭、随时热切换，在 `employee` 模式下担任只读同行质询者（Peer Critic）并共同参与全员共识收敛；Global / Project 常驻专岗携带 4 段有界模块记忆（`<= 8,000` 字符），支持一键转正与工作台直聊（关闭时脏 worktree `409 Conflict` 防护）。 |
| **Legacy Pipeline 兼容层**（Sunset · `planner` 模式） | 显式 `workflow` 任务、历史只读 `PipelineTab` | `TaskRouter`、`PlannerAgent`（`planner-<task_id>`）、`Advisor` / `NoProgressAdvisor`、`WorkerPool`、`WaitService`、`ConsultService`、`SpawnService` | `task_plans`、`task_steps`、`task_waits`、`step_workspaces`、`step_attempts`、`agent_spawns` | 仅服务显式 `workflow` 预设、历史 `steps > 0` 任务只读查看及 `LOOPER_DEFAULT_COORDINATOR_MODE=planner` 测试夹具；无 workflow 的旧 `planner` 任务在 `restart` / `start_over` 时自动切换至 `employee` 模式。 |
| **观测、极速传输与旁路消费层**（Realtime SSE & Async Consumers） | `Dashboard`（含四维协作看板）、`Message stream`、`Memory 记忆`、`Intents`、`Ledger 账本` | `Broadcaster`（`GET /api/v1/events/stream` + 30ms 合帧）、Web `RealtimeHub`、零 PG `activity.py`、`db/collab_metrics.py`、`SpecialistMemoryDistillService`（RFC 0001）、`memory_closeout` / `MemoryDraftService`、`IntentRecognitions`、`LedgerReconciler` | `activity`、`task_outcomes`、`source_events`、`intents`、`memory_candidates`、`learning_proposals`、`ledger_items` | 以零活跃轮询 SSE 驱动 Web / Desktop / iOS 实时刷新；零 LLM 成本计算四维协作效率指标；异步完成常驻专岗模块记忆蒸馏、知识库候选起草、意图提取与账本对账。**与前台回合完全解耦，零阻塞影响**。 |

### 1.2 层级之间的受控契约

1. **前台总秘书 → 数字员工（三路确定性单跳委派 `looper_delegate`）**
   - 认证操作者回合中，前台总秘书调用 `looper_delegate(to_manager_id, subject, brief, task_id?, session_mode?)`，写入 `employee_collab_requests`（`hop_depth=0`，禁止二次转交防环），并按三条确定性路径投递：
     - **传入 `task_id`**：直达该任务绑定的 `task:web:<task_id>`（跳过目标员工 `main`，归档会话自动恢复）；
     - **新任务（`session_mode="new_task"`）**：事务内预分配 `coordinator_mode='employee'` 任务与干净的 `task:web:<task_id>` 会话并立即唤醒，并发接多单零阻塞、零串味；
     - **纯只读咨询（`session_mode="home"`）**：路由至目标员工 `main` 秒答回传。
2. **数字员工协调者 ↔ `LiveWorkerPool` & 单 Task Room（事件驱动自治契约）**
   - 协调者通过进程内 Streamable HTTP MCP（`POST /api/agent/v1/mcp`）调用 `looper_worker_start` / `looper_worker_send` / `looper_worker_list` / `looper_worker_read` / `looper_worker_stop` / `looper_task_finish`，并由代码强制按 MCP Token 判定席位身份。
   - 房间消息通过自然 `@mention` 触发并发安全行内直推（`steered` / `queued` / `woken` / `resumed` / `ignored`），无需经过协调者传声筒；超过双维 3 轮往返触发硬熔断（`delivery_state='circuit_broken'`）自动唤醒 `@lead` 裁决。
   - **全员共识收敛**：`looper_task_finish(status="completed")` 校验 `LiveWorkerPool.consensus_status(task_id)` 无运行中席位且无未闭环 `open_concerns`（包含工作席位与可选 Peer Critic Reviewer 提出的质疑线程），除非 `@lead` 裁决后显式传入 `override_consensus=True`。
3. **后台执行面 → 前台会话（持久事件驱动 + 零轮询实时推送）**
   - **门禁原话保真**：`looper_task_gate_reply` 仅传递用户原话或逐字 `excerpt` 写入 `task_user_gate_messages`；`GateCourier` 轮询未投递门禁回传原渠道卡片。
   - **终态汇报与实时流**：任务终态经 `CompletionService` / `CHAT_NOTICE` 经 `OutboundGateway` 可靠回传；实时进度（`answer.thinking`、`agent.tool.start`、`live_worker.delta`、`room.message`、`*.changed`）经 `GET /api/v1/events/stream`（30ms 微批合帧）直推 Web / Desktop / iOS；Lark Bot 与 Telegram Bot 则分别通过原生 CardKit v1 流式卡片与 `TelegramStreamTracker` 原地流式刷新。

### 1.3 分层架构全景图

```mermaid
flowchart TD
    subgraph Ingress["外部渠道、极速传输与接入层 (Ingress)"]
        U_Web["Web / macOS Desktop / Swift 6 iOS\n(HTTP/1.1 Keep-Alive + gzip + 全局 SSE RealtimeHub)"]
        U_Lark["Lark Bot / CLI\n(长连接 + CardKit v1 流式卡片 / PATCH 回退)"]
        U_TG["Telegram Bot\n(concurrent_updates 16 + TelegramStreamTracker + Typing)"]
        U_CLI["loopercli / API Client (lpc_ Token)"]
    end

    subgraph FrontDesk["L1 前台总秘书 (Front-Desk Executive Secretary)"]
        GR["Global Message Router (R0-R4 / legacy_bot) + SQLiteInbox WAL"]
        SR["SessionRouter + ManagerSession\n(main / operator / task / client / group / dm)"]
        MGR["ManagerAgent: manager\n(Cut 1 T+0ms Ack + 0-DB 快路径 + Live Steer)"]
        OPS["ManagerOps (3路 looper_delegate / looper_task_* 权限校验)"]
        OGW["OutboundGateway + Outbox\n(每 chat_id 并发 FIFO + channel_outbox + 限速/熔断)"]
    end

    subgraph Coordinator["L2 数字员工直控协调层 (Default employee Mode)"]
        DE["Digital Employee Coordinator\n(manager-<domain> / task:web:<task_id> / schedule:<id>)"]
        LEG["Legacy Pipeline 兼容层 (Sunset)\n(TaskRouter -> PlannerAgent -> task_plans/steps)"]
    end

    subgraph Execution["L3 活体执行池、单 Task Room 与常驻专岗"]
        LWP["LiveWorkerPool (双工 Chat/Steer 席位复用)\n(WarmAcpPool + CodexSharedServerPool + 进程内 HTTP MCP)"]
        ROOM["单 Task AgentRoom (room_messages)\n(自然 @mention 唤醒 + 3轮硬熔断 + 全员共识 + 可选 Peer Critic)"]
        SPEC["Global / Project 常驻专岗 Specialists\n(4段有界模块记忆 + 工作台直聊 409 脏工作树保护)"]
        GIT["Git & Worktree 极速层\n(单进程 Diff + GitCatFileBatchPool + 3层创建 + <1ms Trash Rename)"]
    end

    subgraph Storage["共享持久状态与事件总线"]
        BUS["MessageBus (内存队列 + WAL 组提交追加 Delta 日志)"]
        PG["PostgreSQL\n(chat_* / tasks / live_worker_* / room_* / worker_specialists / channel_outbox)"]
        SSE["Broadcaster (GET /api/v1/events/stream + 零PG Activity SSE + 30ms 合帧)"]
    end

    subgraph AsyncLayer["观测与旁路异步消费层 (Async Consumers)"]
        MET["四维协作效率监控 (Zero-LLM-Cost collab_metrics)"]
        DIST["SpecialistMemoryDistillService (RFC 0001 异步蒸馏 + CAS)"]
        MEM["memory_closeout + MemoryDraftService"]
        INT["IntentRecognitions + intent_rule_engine + LedgerReconciler"]
    end

    U_Web --> GR
    U_Lark --> GR
    U_TG --> GR
    U_CLI --> SR

    GR --> BUS
    BUS --> SR
    SR --> MGR
    MGR --> OPS
    MGR --> PG
    MGR -->|"分支 A: 直答 / 流式增量"| OGW
    OGW --> U_Web
    OGW --> U_Lark
    OGW --> U_TG

    OPS -->|"分支 B1: 3路 looper_delegate"| DE
    OPS -->|"分支 B2: employee 默认建单/控制"| DE
    OPS -.->|"仅显式 workflow / planner 兼容"| LEG

    DE <-->|"0额外规划轮次: looper_worker_* / looper_task_finish"| LWP
    LWP <-->|"Wake-on-Mention / 全员共识"| ROOM
    ROOM -->|"熔断升级 / 完工唤醒"| DE
    SPEC <-->|"冻结注入模块记忆 / 工作台直聊"| LWP
    LWP --- GIT

    DE --> PG
    LWP --> PG
    ROOM --> PG
    DE -->|"门禁 / 终态汇报"| OGW

    PG --> SSE
    LWP -->|"30ms 合帧内存直推"| SSE
    SSE --> U_Web
    PG --> MET
    LWP -.->|"任务结束触发"| DIST
    PG --> MEM
    PG --> INT
```

---

## 2. 端到端时序图与数据流图

### 2.1 端到端通信时序图（前台流式接待 → 数字员工直控 → 单 Task Room `@mention` 自治与共识收敛）

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (Web / Desktop / iOS / Lark / Telegram)
    participant Ch as Channel Adapter & Global Router
    participant Bus as MessageBus (WAL 组提交)
    participant Sec as 前台总秘书 ManagerAgent
    participant DE as 数字员工协调者 (task:web:<task_id>)
    participant Pool as LiveWorkerPool (HTTP MCP + 预热池)
    participant Room as 单 Task Room (room_messages)
    participant DB as PostgreSQL & Broadcaster SSE
    participant Out as OutboundGateway (每 chat 并发 FIFO)

    User->>Ch: 发送消息 (Web / Lark Bot / Telegram Bot)
    Ch->>Ch: 鉴权 / 准入 / SQLiteInbox(WAL) 去重 / R0-R4 路由
    Ch-->>User: 即时反馈 (Lark Get / Telegram 👀 + typing 心跳)
    Ch->>Bus: publish(USER_MESSAGE, 活跃回合自动附 delivery=steer)
    Bus->>Sec: 投递至 SessionRouter (0-DB 快路径 + config_revision 缓存)
    Sec-->>Ch: Cut 1 T+0ms 即时 thinking 确认 (Web / Lark / Telegram)

    opt 操作者回合中追发消息 (delivery=steer)
        User->>Ch: 发送补充纠偏
        Ch->>Sec: MidTurnInputs 原地并入当前活跃 Turn
        Sec-->>Ch: STATUS_UPDATE(phase=False, merged_ack=True)
        Note over Ch: Web 渲染 steer=merged；IM 忽略防孤儿 ⏳ 气泡
    end

    alt 分支 A：前台只读直答闭环
        Sec-->>Ch: 流式 thinking_delta / tool_start / answer.delta
        Note over Ch: Web 30ms SSE 合帧；Lark CardKit v1 250ms 打字机；Telegram 0.8s 原地编辑
        Sec->>Out: AGENT_REPLY 原地终态收敛并 settle
        Out-->>User: 单气泡零重复最终答复
    else 分支 B：默认 employee 模式任务交付 (looper_delegate 或 looper_task_create)
        Sec->>DB: 原子创建 Task(coordinator_mode=employee) + 登记 task:web:<task_id>
        Sec-->>User: 秒回启动确认 / WorkDelegationCapsule 胶囊
        Sec->>DE: 唤醒每任务独立协调会话 (0 额外规划轮次)

        DE->>Pool: looper_worker_start(backend, web, 可选 peer_critic reviewer)
        Note over Pool: 0ms 领养 WarmAcpPool / CodexSharedServerPool + 进程内 HTTP MCP
        Pool-->>DB: 内存直推 live_worker.state / live_worker.delta (30ms SSE 合帧)

        loop 单 Task Room @mention 异步自治协作
            Pool->>Room: backend 发帖 "@web 接口字段已提交 commit abc"
            Room->>Pool: Wake-on-Mention 0ms 内联直推 (steered / queued / woken / resumed)
            Pool->>Room: web 回复 "@backend 已对齐" (resolved_by=peer)
            opt 启用可选 Peer Critic Reviewer
                Pool->>Room: reviewer 质询 "@backend 边界空值未处理" (cc_planner=True)
                Pool->>Room: backend 热修并回复答复关闭质疑线程
            end
            opt 双维超过 3 轮乒乓
                Room->>DE: delivery_state=circuit_broken 硬熔断并唤醒 @lead 裁决
            end
        end

        Pool->>DE: 全员 looper_worker_done (进入 idle 保活，保留 KV Cache)
        DE->>Pool: looper_task_finish(status=completed) 校验 consensus_status 全员一致
        Pool->>DB: 更新 tasks 终态、写 task_outcomes、触发异步 specialist_memory_distill
        DE->>Out: 推送交付总结 (经 GateCourier / CompletionService / OutboundGateway)
        Out-->>User: 收到任务完成汇报与四维协作体检单
    end
```

### 2.2 数据与事件流向图（核心状态表与旁路消费拓扑）

```mermaid
flowchart TD
    subgraph ChatStore["前台会话与路由持久化"]
        T_CH["channel_configs / channel_chat_admissions / routing_rules"]
        T_MSG["chat_messages / chat_threads / chat_message_routes"]
        T_SES["agent_sessions / manager_sessions / operator_sessions / api_sessions"]
        T_INB["SQLiteInbox (LarkInbox / TelegramInbox WAL+NORMAL)"]
    end

    subgraph EmployeeStore["数字员工、活体 Worker 与常驻专岗持久化 (Migration 2770)"]
        T_TSK["tasks (coordinator_mode / coordinator_session_key / review_enabled / human_interventions)"]
        T_LWP["live_worker_dispatches / live_worker_events"]
        T_ROM["room_messages (thread_id / round_no / delivery_state / resolved_by) / room_reads / room_consults"]
        T_SPC["worker_specialists / specialist_memories / specialist_memory_revisions"]
        T_GAT["task_user_gates / task_user_gate_messages / task_user_gate_posts"]
        T_WRK["task_worktrees / llm_records / activity / task_outcomes"]
        T_LEG["Legacy Pipeline 兼容表: task_plans / task_steps / task_waits / step_workspaces"]
    end

    subgraph DeliveryStore["回传、实时流与出站持久化"]
        T_EVT["manager_events"]
        T_OUT["channel_outbox"]
        T_PRO["proactive_deliveries"]
        T_SSE["Broadcaster 内存环形缓冲 (GET /api/v1/events/stream)"]
    end

    subgraph SideStore["观测与旁路异步消费者"]
        T_MET["4D collab_metrics (Zero-LLM SQL 聚合)"]
        T_MEM["memory_candidates / memory_candidate_revisions / memory_draft_lease"]
        T_INT["source_events / intents / intent_recognitions / intent_rule_executions"]
        T_LDG["ledger_items / ledger_events"]
    end

    T_INB --> T_CH
    T_CH -->|"R0-R4 目标管家与能力上限"| T_MSG
    T_MSG --> T_SES
    T_MSG -->|"looper_delegate / looper_task_*"| T_TSK

    T_TSK --> T_LWP
    T_LWP <-->|"自然 @mention 与共识线程"| T_ROM
    T_SPC <-->|"冻结记忆注入 / 晋升 / 异步蒸馏"| T_LWP
    T_TSK --> T_GAT
    T_LWP --> T_WRK
    T_TSK -.->|"仅显式 workflow / legacy planner"| T_LEG

    T_GAT -->|"GateCourier"| T_OUT
    T_TSK --> T_EVT
    T_EVT --> T_OUT
    T_OUT --> T_PRO

    T_LWP -->|"30ms 合帧零PG直推"| T_SSE
    T_ROM --> T_SSE
    T_WRK --> T_SSE

    T_LWP --> T_MET
    T_ROM --> T_MET
    T_WRK --> T_MET
    T_TSK --> T_MEM
    T_MSG --> T_MEM
    T_MSG --> T_INT
    T_INT --> T_TSK
    T_TSK --> T_LDG
    T_GAT --> T_LDG
```

---

## 3. 六阶段全链路拆解（附源码路径与关键表）

### 阶段 1 — 多渠道接入、IM 流式对等与会话路由（Ingress, Streaming & Routing）

**核心目标**：以亚秒级低延迟接纳全端输入，在进入大模型前完成鉴权、持久化去重、防注入隔离、目标管家选择与 `SessionKey` 边界隔离。

1. **Web / macOS Desktop / 原生 Swift 6 iOS 极速接入**
   - **HTTP/1.1 Keep-Alive + `gzip` + `wire_diet`**：`looper/agents/http_server.py` 支持持久连接复用（`timeout=30, max=200`）与 `> 1024B` 可压缩响应自动 `gzip`；`looper/agents/v1_domains/operator_chat_history.py` 提供可选 `wire_diet=true` 裁剪超长历史消息体并配套 `operator_chat.message_detail` 按需展开。
   - **统一全局 SSE 总线与聊天流**：`GET /api/v1/events/stream`（`?topics=`、`Last-Event-ID` 断点续传与 `resync_required`、15s 心跳）由 Web 单例 `RealtimeHub`（`web/src/lib/realtime-hub.ts` + `useRealtimeTopic`）、`Looper Desktop` 主进程 SSE 客户端与 iOS `LooperKit` 共同订阅，**连通期间零活跃定时轮询**；单轮对话由 `looper/agents/v1_domains/operator_chat_streams.py` 与 `WebChannelAdapter`（`looper/agents/channels/web.py`）推送 `turn.started`、`answer.thinking`、`agent.tool.start`、`answer.delta`、`answer.final`、`task.event` 与 `chat.message`（30ms / 256 字符微批合帧，工具/终态屏障立即 flush）。
   - **Mobile & Remote Relay**：经 `looper/agents/mobile_auth.py`、`mobile_devices` 表与 `looper/relay/client.py` 接入，远端强制 HTTPS 与证书指纹锁定，设备吊销时 `Broadcaster` 即时断开全部活跃流。
2. **Lark Bot & Lark CLI 通道（`v2.15.92` 原生流式升级）**
   - **CardKit v1 原生流式卡片**：`looper/agents/channels/lark_api.py`、`lark_transport.py`、`lark_single_card.py` 与 `lark_bot.py` 为 `BotTransport` 默认启用 `single_card_streaming=True`（`CliTransport` 保持 `False`），使用 CardKit v1 schema 2.0（`streaming_mode=True`、250ms 打字机节奏、单调递增 `sequence`、远端图片中性化）实时渲染 `thinking_delta`（正文开始后自动折叠）、`tool_start`（`🔧 <tool>`）与 `answer.delta`，并在结束时原地定稿（超过 28 KiB 自动按平衡代码围栏拆分为续发消息）。
   - **一次性自动回退 `SingleCardReply`（`PATCH`）**：若租户/应用返回 HTTP 400/403/404 或权限/不支持错误码，`LarkApi` 仅打一次告警并置位能力标记，当前回合及后续回合无损自动回退至交互卡片 `PATCH` 模式（1.2s 节奏，封顶 18 次中间编辑），不丢任何回复。
   - **非阻塞入站、Pre-Redact 与并发出站**（`looper/agents/channels/lark.py`）：冷路径 `_sender_name()` 移出 `_ingress_lock`（配合 `asyncio.timeout`）；准入即发 `Get` 表情；`observe_chat` / `record_message_route_safe` 移入后台追踪任务；被忽略的 `STATUS_UPDATE`（含 `merged_ack=True`）在正则脱敏前直接跳过；出站改由每 `chat_id` 独立 FIFO 并发 worker 池执行（`_OUTBOUND_CHAT_CONCURRENCY = 8`），彻底消除跨群队头阻塞。
3. **Telegram Bot 通道（`v2.15.92` 原地流式与并发升级）**
   - **`TelegramStreamTracker` 原地流式刷新**（`looper/agents/channels/telegram_stream.py`、`telegram.py`）：消费 `thinking_delta`、`tool_start` 与累积 `answer.delta`，以约 `0.8s` `editMessageText` 节流节奏原地更新单气泡（解除 18 次编辑上限，遇到 429 `RetryAfter` 自动退避且不丢失累计正文，Markdown 解析失败自动降级纯文本）；终态 `AGENT_REPLY` 原地覆盖收敛（`<= 4,096` 字符单消息完成，`> 4,096` 字符首段原地覆盖 + 续段顺序发送）。
   - **即时 `typing` 心跳、群聊 `👀` 与高吞吐入/出站**：`TelegramTypingTracker` 准入即发 `sendChatAction("typing")` 并每 ~4.5s 续期；已准入群聊/超级群与私聊一样获得非阻塞 `👀` 回执；开启 `Application.builder().concurrent_updates(16)`；`TelegramInbox`（`looper/agents/channels/telegram_inbox.py`）对已由 `PollingRequest` 落盘的 `update_id` 跳过重复 SQLite 写入；出站改为每 `chat_id` 并发 FIFO worker 池（`DEFAULT_OUTBOUND_CONCURRENCY = 16`）。
4. **持久化 WAL 收件箱、Global Router 与 `SessionKey` 隔离**
   - **WAL 收件箱**：`looper/agents/channels/sqlite_inbox.py`（`SQLiteInbox`，同时服务 `LarkInbox` 与 `TelegramInbox`）在独立 I/O 线程启用 `PRAGMA journal_mode = WAL`、`PRAGMA synchronous = NORMAL` 与 `PRAGMA busy_timeout = 5000`。
   - **Global Message Routing（R0–R4）**（`looper/agents/channels/chat_routing.py`、`chat_router_role.py`）：支持默认 `legacy_bot` 与可切换的 `global_router`（`channel_chat_admissions` 解耦准入策略 + R0 `access_scope` 硬裁剪 → R1 `#alias` / `/as` → R2 `routing_rules` → R3 线程/门禁亲和 → `/stop` 快路径 → R4 无工具 `chat_router` 意图路由，配合 `untrusted.py` 防注入围栏）。
   - **强类型 `SessionKey` 隔离**（`looper/agents/session_routing.py`）：涵盖 `main`、`operator:web:op-<32hex>`、每任务协调会话 `task:web:<task_id>`（归属 `FULL_CAPABILITY_KINDS`）、定时续跑 `schedule:<schedule_id>`、`client:api:<client_id>`（仅开放 `CLIENT_TOOLS` 4 个受控工具）、`group:<channel>:<chat>[~<fp>]` 与 `dm:<channel>:<chat>`，并由 `ResidentPool` 统一做 LRU 常驻准入。

---

### 阶段 2 — 前台总秘书热路径、全渠道 Live Steer 与三路委派（Front-Desk Turn）

**核心目标**：压缩热路径首字响应至 `<50ms` 级，全渠道支持无孤儿气泡的运行中 `steer` 插话，并精准分流直答、三路委派与 `employee` 任务控制。

1. **Manager 热路径快通道与 Cut 1 即时确认**（`looper/agents/tiers/manager.py`）
   - **Cut 1（`T+0ms` 即时确认）**：`_is_instant_ack_eligible` 覆盖 `{"web", "lark", "lark_bot", "telegram"}`（排除命令、引用回复与 API Client），入站瞬间即发射 `thinking` 状态（`turn_started` 仅限非 API Web 会话）。
   - **0-DB 快速路由与快照缓存**：常规热回合走内存优先路由守卫 + `config_revision` 快照缓存，并行化只读上下文装配，跳过未变更的静态提示词与 HTTP MCP 配置重写。
2. **全渠道操作者中途插话（`delivery="steer"` + `merged_ack=True`）**（`looper/agents/mid_turn_input.py`、`status_line.py`）
   - 在 Web、Lark 与 Telegram 中，若当前聊天存在活跃在途回合，操作者追加发送（非 `/queue`、`/stop`、`/new`）自动携带 `delivery="steer"`；底层支持双工 steer 的 Runtime 立即并入当前 Turn（每回合最多 `MAX_MERGED = 3` 条）并在总线日志 `mark_consumed` 防重启重放。
   - 并入确认状态携带 `phase=False, merged_ack=True`：Web 端将其映射为 `agent.phase(steer="merged")`，而 IM 端 `status_line.py` 将其归类为 `StatusKind.IGNORED` 并在脱敏前跳过，彻底消除 IM 端卡死的孤儿 `⏳` 气泡。
3. **三条消费分支**
   - **分支 A — 前台只读直答**：状态巡检、记忆/知识库读取、线索或历史会话检索当场流式直答。
   - **分支 B1 — 三路确定性 `looper_delegate`**（`looper/agents/ops/delegate.py`）：按 `task_id`（直达原任务会话）、`session_mode="new_task"`（事务预分配 `employee` 任务与干净 `task:web:<task_id>`）或 `session_mode="home"`（只读咨询 `main`）单跳唤醒目标数字员工。
   - **分支 B2 — `employee` 任务建单与控制**（`looper/agents/ops/tasks.py`、`looper/agents/projects.py`）：`looper_task_create(start=true)`、`looper_task_instruct`、`looper_task_gate_reply`（严格原话保真）与 `looper_task_control` 均先写 PostgreSQL 事务，再唤醒目标数字员工或总线。

---

### 阶段 3 — 数字员工直控协调（`employee` 默认模式）与 Legacy Pipeline 下线

**核心目标**：消除冷启 `PlannerAgent` 规划税，由持有领域上下文的数字员工直接统筹活体执行席位，并确保历史任务平滑过渡。

1. **生产默认 `employee` 模式全入口打通**（`looper/agents/live_workers.py`、`looper/agents/projects.py`）
   - `default_coordinator_mode()` 在生产环境默认返回 `"employee"`（可通过 `execution.default_coordinator_mode` 或 `LOOPER_DEFAULT_COORDINATOR_MODE` 覆写；既有隔离测试夹具固定为 `"planner"` 保证零回归）。
   - `start_ready_task`、`QuickSquad` 与 `kind="agent"` 定时任务（`continues_schedule_session=True` 绑定 `schedule:<schedule_id>`，否则绑定 `task:web:<task_id>`）在无显式 `workflow` 预设时直接置任务为 `executing` 并唤醒归属数字员工，**零额外规划 LLM 轮次**。
   - `projects.control_task()` 为 `employee` 任务提供完整生命周期控制：`stop` / `cancel` 释放全部活体 Worker、停止在途协调会话、写 `task_outcomes` 并通知 `scheduler.task_ended()`；`restart` / `start_over` 释放/销毁旧句柄并重新唤醒 `task:web:<task_id>`。
   - **遗留 `planner` 任务自动平滑切换（`v2.15.92`）**：对无 `workflow` 绑定的历史 `planner` 任务执行 `restart` / `start_over` 时，在 `default_coordinator_mode() == "employee"` 且 `live_workers` 就绪的前提下自动持久化切换为 `coordinator_mode='employee'` 并交由数字员工接管。
2. **数字员工协调者 MCP 工具契约**（`looper/agents/ops/live_workers.py`）
   - 提供 `looper_worker_start`、`looper_worker_send`、`looper_worker_list`（附带 `consensus` 状态）、`looper_worker_read`、`looper_worker_stop`、`looper_specialist_list` 与 `looper_task_finish`；Worker 侧通过 `looper_worker_done` 汇报阶段完成并触发协调者唤醒（全部同伴完工即刻唤醒，尚有同伴在跑则 2s 防抖聚合）。
3. **Legacy Pipeline 兼容路径（Sunset）**（`looper/agents/tiers/task.py`、`planner.py`）
   - 仅当任务绑定显式 `workflow` 预设或环境显式锁定 `planner` 模式时，才经 `TaskRouter → PlannerAgent → task_plans / task_steps` DAG 编排执行；前端对 `coordinator_mode === "employee" && steps.length === 0` 自动隐藏旧 `Pipeline` / `Planner` 创建入口，历史 `steps > 0` 任务保留只读视图。

---

### 阶段 4 — `LiveWorkerPool`、单 Task Room `@mention` 自治、Peer Critic 共识与常驻专岗

**核心目标**：通过进程池化、HTTP MCP、前缀缓存冻结、Git/Worktree 极速化与单房间对等自治，把多 Agent 协同的通信延迟与重复冷启成本压到最低。

1. **极速运行时底座与 KV Cache 冻结**
   - **Option-A 空白 ACP 预热池**（`looper/agents/runtimes/warm_pool.py`）：`WarmAcpPool` 按 `WarmProcessKey`（剥离 `cwd` / `prompt_file` / `mcp_servers` / `model` 等会话级参数，严格遵循 1 进程 = 1 会话隔离）后台预热仅完成 `initialize` 的空白进程（默认 `max_total=4`），`adopt_initialized` 0ms 原子领养并异步补池。
   - **静/动态 Prompt 拆分与 `v=3` 冻结签名**：支持原生 `_meta.antigravity.systemPrompt.append` 的 ACP 服务端在 `session/new` 直接注入静态身份、席位契约、真实项目知识与工具定义（`session/load` 不重发且首轮 User Prompt 不重复拼接）；同任务续跑或职责微调通过 `<assignment_update>` 增量下发，保证前缀 Prompt Cache 高命中。
   - **共享进程内 Streamable HTTP MCP**（`looper/agents/http_mcp.py`）：由 `AgentHTTPServer` 直接暴露 `POST /api/agent/v1/mcp`（保留 Bearer Token 作用域隔离与 `looper mcp-server` stdio 回退），免去每会话拉起独立 stdio MCP 子进程。
   - **`CodexSharedServerPool` 与模型列表缓存**（`looper/agents/runtimes/codex_steer.py`、`model_listing.py`）：常驻 `codex app-server` 多会话复用并带 5 分钟配置指纹模型缓存。
   - **Git & Worktree 极速层**（`looper/agents/task_changes.py`、`task_workspaces.py`）：`read_diff` 通过零 Git 输入指纹缓存（命中 0 子进程）+ 单次批量 `git diff` + 有界 `GitCatFileBatchPool` 将最多 61 个子进程压至 0–1 个；Worktree 创建走 3 层加速（`WorktreePreparationPool` → APFS CoW 模板 → `checkout.workers=4`），删除走带仓库根路径边界防护的 `<1ms` O(1) 同卷 Trash Rename + `WorktreeTrashReaper` 后台异步清理。
2. **单 Task Room `@mention` 自治与双维 3 轮硬熔断**（`looper/agents/room.py`、`live_workers.py`）
   - **自然 `@mention` 与并发安全 Wake-on-Mention**：从正文提取 `@backend`、`@web`、`@all`、`@lead` / `@coordinator`（忽略代码块与邮箱），在 per-`(task_id, seat_key)` 锁保护下内联直推完整正文与 `refs`，记录 `room_messages.first_action_at` 与 `delivery_state`：
     - `working`（支持 steer）→ `0ms` 原生双工 `steer`（`steered`）；
     - `working`（不支持 steer）→ 队尾 `pending_prompts`（`queued`，严禁强行 `interrupt`）；
     - `idle` → 0ms 拉起新 turn（`woken`）；
     - `released` → 按 `provider_session_id` 无损热恢复（`resumed`，5 分钟滑窗最多 3 次防抖）；
     - 失败/超限 → `ignored` 并通知 `@lead`。
   - **双维 3 轮乒乓硬熔断与确定性 `resolved_by`**：在 `task_transaction` 锁内同时检测任意两席位对往返超 3 轮（6 条）与多人线程总消息数超 `min(12, max_rounds * max(2, distinct_peers))`，触发后置 `delivery_state='circuit_broken'` 硬阻断后续 peer 唤醒并仅唤醒 `@lead` 一次；线程解决状态由确定性状态机写入 `resolved_by`（`peer` / `coordinator` / `operator` / `timed_out`），零额外 LLM 开销。
3. **全员共识收敛与可选只读 Peer Critic Reviewer**
   - `live_workers.review_enabled` 全局默认 `false`（支持单任务 `tasks.review_enabled` 与 `POST /api/v1/live_workers/set_review` 随时热开关）。
   - 启用后，Reviewer 在 `employee` 模式下作为单房间内平等的只读同行质询者（Peer Critic），放开 `WORK <-> REVIEW` 双向 `question`/`answer`（强制 `cc_planner=True`）；`LiveWorkerPool.consensus_status(task_id)` 汇总 `ready`、`agreed_seats`、`working_seats`、`open_concerns`，`looper_task_finish(status="completed")` 要求全员无在途回合且无未闭环质疑线程（除非 `@lead` 显式 `override_consensus=True`）。
4. **Global / Project 常驻专岗与工作台直聊**（`looper/db/specialists.py`、`looper/agents/v1_domains/specialists.py`、`specialist_memory_distill.py`）
   - 支持跨项目 `Global Specialist`（`scope='global'`）与项目内 `Project Resident Worker`（`scope='project'`）全套 CRUD（`/api/v1/specialists/*`）及任务临时工一键转正（`/api/v1/specialists/promote_from_dispatch`）。
   - 每个常驻专岗维护 4 段有界模块记忆（`<= 8,000` 字符，派单时冻结 `memory_version_used` 保护 KV Cache），任务结束后由注册在 RFC 0001 `Group.MEMORY` 下的 `specialist_memory_distill`（`SpecialistMemoryDistillService`）异步蒸馏，带零 LLM 仓库路径校验、`protected_tokens` 保守草稿降级及 CAS 版本提交/审批/回滚。
   - 工作台通过 `operator_chat.send`（`target.kind = "live_worker" | "specialist"`，`delivery="steer"`）直连对话：独立直聊使用 `worker-chat:` 线程隔离，对活跃任务 Worker 的人工干预自动镜像写入 `room_messages(sender_kind='operator', via='operator_direct')` 并累加 `tasks.human_interventions`；关闭直聊（`/api/v1/specialists/direct_chat/close`）执行 fail-closed 脏工作树检测，存在未提交改动或未合入 commit 时返回 `409 Conflict`（`worktree_dirty`），除非显式确认 `force=true`。

---

### 阶段 5 — 后台回传、零轮询实时推送与前端极速交互栈（Feedback, SSE & Outbound）

**核心目标**：保证后台门禁、花费挂起与终态通知在重启和限流下准确不重发，同时让 Web / Desktop / iOS 实现零白屏、60fps 的实时白盒观测体验。

1. **门禁与终态可靠回传**（`looper/agents/gate_courier.py`、`completion_service.py`、`channels/outbound.py`、`channels/proactive.py`）
   - `GateCourier`（每 2s 扫库）将 `task_user_gates` 阻塞门禁以交互卡片推回原会话并记录 `task_user_gate_posts` 供引用反查；`CompletionService` 经 `manager_events` 聚合终态汇报（超时或群聊/API 会话无损回退确定性 `CHAT_NOTICE`）。
   - 外部渠道写操作经 `Gateway`（按 `app_id` 共享令牌桶、并发槽与 5 次/30s 熔断器）、`Outbox`（`channel_outbox` 幂等落表、`authorize_send` 核验 run 未过时、重启 `recover` 恢复）以及 `proactive_deliveries`（正文 32 KiB 保留 14 天、回执保留 90 天）可靠交付。
2. **热路径查询并行化与零 PG Activity SSE**（`looper/agents/projects.py`、`overview.py`、`v1_domains/activity.py`、`db/connection.py`、`serve.py`）
   - `task_detail` 与 `build_overview` 通过 `asyncio.gather` 并行查询独立只读视图，并配 2s 短 TTL 水印校验 LRU 投影缓存；`tasks.activity_stream` 直接消费 `Broadcaster` 内存结构化 payload 实现热路径 0 次 PG 反查；启动阶段单条 SQL 预加载 `schema_migrations` 并懒启动未配置的后台轮询循环。
3. **Web / Desktop / iOS 极速人体工学栈**
   - **Web**：SWR 零白屏切换 + 悬停/按下/邻项预取；`rAF` + `isInputPending` 流式调度 + 块级缓存 Markdown + `@tanstack/react-virtual`（>40 行虚拟滚动）+ Per-Key Store 精确订阅；首帧 `<16ms` `Cmd+K`；6 会话 LRU 终端 PTY 保活 + 8ms 协作排空 + WebGL；全键盘流（`Mod+F` 会话内搜索、`Mod+/` 快捷键浮层）+ 在线状态感知未读自动已读 + 连续多文件 Diff（SWR 缓存与行评草稿防丢）。
   - **Desktop & iOS**：`Looper Desktop` 延迟初始化队列 + 后台节流租约 + 多弹窗重启恢复 + 托盘/弹窗常驻专岗与共识指示；原生 Swift 6 `LooperApp`（`LooperKit`）对齐零轮询全局 SSE、共识胶囊、折叠四维评分卡与常驻专岗 1:1 直聊（含脏 worktree 409 强关确认）。

---

### 阶段 6 — 旁路异步消费者与四维协作监控（Metrics / Memory / Intents / Ledger）

**核心目标**：全程独立于前台回复路径、零阻塞异步沉淀可量化的协作效率指标、知识记忆、业务意图与事项账本。

1. **零 LLM 成本四维协作效率监控**（`looper/db/collab_metrics.py`、`looper/agents/v1_domains/metrics.py`）
   - 暴露 `/api/v1/metrics/task_collaboration`（单任务体检单）与 `/api/v1/metrics/collaboration_overview`（全局概览），完全基于 PostgreSQL 持久化记录实时聚合四个维度：
     - **速度与并行度**：端到端墙钟、活跃区间并集墙钟（剔除人类等待）、首 Worker 排队耗时、有效并发度（ECR）、严格有界 `[0%, 100%]` 协调税占比；
     - **沟通与自治度**：房间消息数、Peer 线程数、对等闭环率（PRR）、Mention-to-Action P50/P95、平均轮次、熔断次数与忽略率；
     - **成本与缓存经济学**：总花费/Token、Prompt Cache 命中率、无效返工占比与成本；
     - **交付质量与省心度**：一次通过率、评审打回数、快修轮次与人工介入次数（`human_interventions`）。
2. **记忆蒸馏与知识库起草**（`specialist_memory_distill.py`、`memory_closeout.py`、`memory_draft_service.py`）
   - 常驻专岗模块记忆经 `SpecialistMemoryDistillService` 异步蒸馏并走 CAS 版本审批；Vault 候选记忆经 `MemoryDraftService`（`LISTEN looper_memory_draft`）生成 diff 修订，绝不未经人工确认自动改写知识库。
3. **意图识别、规则引擎与事项账本**（`intent_recognition.py`、`intent_rule_engine.py`、`db/ledger.py`、`ledger_reconciler.py`）
   - 从 `source_events` 异步提取 `intents` 并按锁序做外部验证与授权建单；`LedgerReconciler` 周期对账 `ledger_items` / `ledger_events`，严格限制终态变更权限仅归操作者本人。

---

## 4. 关键通信原语、运行池与源码/表速查表

| 通信原语 / 基础设施 | 传输载体与存储位置 | 典型用途 | 可靠性与性能保障 | 重启 / 崩溃恢复行为 | 关键源码路径 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **MessageBus（WAL 组提交 + 追加 Delta）** | 进程内 `asyncio.Queue` + `.local/agent-bus/journal.jsonl` & `delivered.txt` | 渠道 ↔ 管家、三路 `looper_delegate`、任务控制与 Legacy 编排信封 | 非瞬态消息走 Leader-Follower WAL 组提交（`append_batch` 单次 `write` + `fsync`，无竞争内联发布）；状态更新写追加式 `_delta`（`claim_notice` / `checkpoint_answer` / `mark_consumed` / `reply_parts`）消除全文件重写；`STATUS_UPDATE` 属瞬态不落盘 | 启动时重放未 delivered 且未 `consumed_into_turn` 信封并按 `message_id` 折叠 delta 后压缩；丢弃旧 Planner/Worker 帧，由 PostgreSQL 驱动任务恢复 | `looper/agents/bus.py`、`looper/agents/message.py` |
| **PostgreSQL 权威状态表（含 Migration 2770）** | PostgreSQL（`chat_*`、`tasks`、`live_worker_*`、`room_*`、`worker_specialists`、`specialist_memories*`、`manager_events`、`channel_outbox` 等） | 跨回合、跨进程、跨重启的唯一事实来源与四维协作指标底座 | ACID 事务 + 行锁/咨询锁 + 幂等唯一键；启动单条 SQL 预加载 `schema_migrations`；`task_detail`/`overview` 并行查询 + 2s 水印 LRU 缓存 | 服务重启后各服务（`LiveWorkerPool`、`GateCourier`、`CompletionService`、`MemoryDraftService`、`LedgerReconciler`、Legacy `TaskRouter`）均以 DB 状态重建 | `looper/db/*.py`、`looper/db/live_workers.py`、`looper/db/specialists.py`、`looper/db/collab_metrics.py` |
| **进程内 HTTP MCP & 预热进程池** | `POST /api/agent/v1/mcp`（共享内存服务）+ `WarmAcpPool` + `CodexSharedServerPool` | 承载 `looper_worker_*`、`looper_room_*`、`looper_task_*` 平台工具与毫秒级 Worker 席位启停 | 免除每会话独立 stdio MCP 子进程；Option-A 进程隔离空白预热池 0ms 领养；`v=3` 前缀冻结 + 原生 ACP `systemPrompt.append` 锁死 KV Cache；保留 `looper mcp-server` stdio 回退 | 进程淘汰/停服统一通过 `proc_tree.end` 回收整棵进程树；`released` 席位可凭 `provider_session_id` 无损热恢复 | `looper/agents/http_mcp.py`、`looper/agents/runtimes/warm_pool.py`、`looper/agents/runtimes/codex_steer.py`、`looper/agents/live_workers.py` |
| **全局 SSE 总线与 IM 原生流式通道** | Web/Desktop/iOS：`GET /api/v1/events/stream`（`Broadcaster` + `RealtimeHub`）+ 零 PG `activity_stream`；Lark：WebSocket + CardKit v1（回退 `PATCH`）；Telegram：Long Polling `concurrent_updates(16)` + `TelegramStreamTracker` | 全端零活跃轮询刷新、实时 `thinking` / `tool_start` / `live_worker.delta` / `room.message`、Lark 250ms 打字机卡片与 Telegram 0.8s 原地流式编辑 | SSE 30ms 微批合帧 + 屏障事件立即 flush + `Last-Event-ID` 补齐；Activity SSE 热路径 0 PG 反查；Lark CardKit 失败一次性自动降级 `PATCH`；Telegram 429 `RetryAfter` 退避不丢文本；`merged_ack=True` 防 IM 孤儿 `⏳` 气泡 | 重启生成新 `server_epoch` 触发客户端全量 resync；未读完的回复已持久化 `chat_messages`；Lark/Telegram 自动重连并借助 WAL `SQLiteInbox` 去重 | `looper/agents/broadcast.py`、`looper/agents/v1_domains/activity.py`、`web/src/lib/realtime-hub.ts`、`looper/agents/channels/lark_single_card.py`、`looper/agents/channels/telegram_stream.py` |
| **出站网关、并发 FIFO 与 WAL 收件箱** | 内存 `Gateway`（令牌桶 + 熔断器）+ 每 `chat_id` 并发 FIFO worker + `channel_outbox` + `proactive_deliveries` + `SQLiteInbox`（`WAL + NORMAL`） | Lark / Telegram 回复、任务终态通知、门禁卡片、主动简报与高并发多群隔离投递 | 每 `chat_id` 保序且跨群并发（Lark 8 并发、Telegram 16 并发）无队头阻塞；`idempotency_key` 幂等入箱、`authorize_send` 防过时通知、`proactive_deliveries` 正文与回执留痕 | 启动自动 `channel_outbox.recover` 恢复未终结行；Lark 3600s 去重窗内可安全重试，Telegram 不确定发送标 `uncertain` 防重复轰炸 | `looper/agents/channels/outbound.py`、`looper/agents/channels/proactive.py`、`looper/agents/channels/sqlite_inbox.py`、`looper/db/channel_outbox.py` |
