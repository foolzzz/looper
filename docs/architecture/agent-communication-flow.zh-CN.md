# Looper Agent 通信流程与前后台产品边界架构

本文基于 Looper 当前实现，系统回答两个核心架构问题：

1. **Agent 的端到端通信流程是什么？** 消息从各渠道进入管家 / 数字员工（Manager）之后，如何在内存总线、数据库状态表、后台编排器、执行器与异步消费者之间传递、协作与回传？
2. **前台数字员工 Session 与后台项目 / 任务 / Agent 的产品与工程边界是什么？** 前台交互面、后台执行面与观测旁路层各自负责什么、通过什么契约解耦？

> 英文总览与各子系统细则见 [Agent System Architecture](agent-system.md)。

---

## 1. 核心分层心智模型（五层研发组织：前台总秘书 → 后台业务小 Leader → 技术骨干 / 资深架构师 / 施工队）

Looper 采用**「前台总秘书（Executive Secretary）+ 后台业务小 Leader（Domain Leaders，与 Project M:N 解耦）+ 后台项目攻坚与架构会诊执行面（技术骨干 Planner + 资深架构师 Advisor + 一线 Worker/Reviewer）+ 观测与旁路消费层」**的解耦组织架构。用户日常只需与前台唯一总秘书自然对话，无需反复选项目或确认建单；专业业务域工作由总秘书一键委派（`looper_delegate`）给对应后台业务小 Leader，由小 Leader 自主跨多个相关 Project 统筹派单，再由各 Project 内的技术骨干与施工队闭环交付。

### 1.1 五层岗位职责与边界对照表

| 架构层次 / 岗位对标 | 工作台 / 产品入口 | 核心后端组件 | 核心持久化表 | 职责边界 |
| :--- | :--- | :--- | :--- | :--- |
| **L1 前台总秘书**（Front Desk · Executive Secretary） | `Work 工作台 → 会话`、`User Gates`、Lark / Telegram / Mobile / CLI | `WebChannelAdapter`、`Lark`/`Telegram` 适配器、`chat_routing`（Global Router R0–R4）、默认 `ManagerAgent`（`manager`）、`SessionRouter`、`MidTurnInputs`、`ops/delegate.py`（`looper_delegate`）、`GateCourier` | `chat_messages`、`chat_threads`、`agent_sessions`、`manager_sessions`、`operator_sessions`、`channel_configs`、`routing_rules`、`employee_collab_requests`、`channel_outbox`、`proactive_deliveries` | 面向操作者的唯一默认接待入口。30 秒只读查证/状态/记忆当场直答；专业业务域需求通过 `looper_delegate` 单跳无感转交后台业务小 Leader，聊天流仅呈现 1 行可折叠委派胶囊；汇总各业务线门禁与终态汇报。**不直接改业务仓库代码，不逼操作者填项目表**。 |
| **L2 后台业务小 Leader**（Domain Leadership · Domain Leaders） | `数字员工中心 (#employee)` 左侧团队花名册（`业务小 Leader`）、`SOUL.md` 组装视角、按需 `Playbooks`、`EntityWatch` 盯盘 | 后台在岗 `ManagerAgent`（`manager-<domain>`，`enabled=true` + `routing_mode="explicit_only"`）、`employee_collab.py`、`entity_watch_poller.py`、`trust_graduation.py` | `managers`、`manager_playbooks`、`entity_watches`、`employee_collab_requests`、`trust_policies` | **按业务域划分，与 `Project` M:N 完全解耦**（如一位核心域小 Leader 同时统筹开发仓、告警排查、QA 与代码评审多个项目）。接过秘书委派后在后台静默统筹：优先查重已有进行中任务（`looper_task_instruct`）或跨一个/多个 Project 直接创建并启动后台任务（`looper_task_create(..., start=True)`），把领域 `Playbook` 传给手下技术骨干；有任务启动时不刷屏，无任务直答或遇高危确认时带小 Leader 署名回传原会话。 |
| **L3–L5 后台项目攻坚与施工面**（Back Office · 技术骨干 / 资深架构师 / 一线施工队） | `Work 工作台 → 任务 / 定时`、项目配置、任务详情页（Plan / Activity / Room / Gates） | `TaskRouter`、**技术骨干** `PlannerAgent`（`planner-<task_id>`）、**资深架构师** `Advisor` / `NoProgressAdvisor`、**一线施工与评审** `WorkerPool`（`worker-*` / `reviewer-*`）、`WaitService`、`RoomService`、`ConsultService`、`SpawnService`、`host_admission`、`cost_holds` | `projects`、`project_documents`、`tasks`、`task_plans`、`task_steps`、`task_requirement_versions`、`task_journal`、`task_waits`、`task_user_gates`、`step_workspaces`、`step_attempts`、`room_messages`、`room_consults`、`agent_spawns`、`cost_holds`、`llm_records` | 承接具体 Project 下的持久化 `Task` 生命周期：技术骨干继承小 Leader 命中的领域 Playbook，拆解 `work / wait / gate` 步骤 DAG 并按反馈动态 `replan`；关键关卡或无进展死循环时邀请资深架构师跨模型会诊破局；一线 Worker/Reviewer 在隔离 worktree 并发施工验收；`WaitService` 零 Token 轮询外部等待条件。**不直接调外部 IM 发送 API**。 |
| **观测与旁路消费层**（Observability & Async Consumers） | `Dashboard`、`Message stream`、`Memory 记忆`、`Intents 意图`、`Ledger 账本` | `Broadcaster`（SSE）、`DigitalEmployeeDaemon`（15m 零 LLM 心跳）、`memory_closeout` / `MemoryDraftService`、`LearningFlywheel`、`IntentRecognitions`、`LedgerReconciler` | `activity`、`task_outcomes`、`source_events`、`intents`、`memory_candidates`、`learning_proposals`、`ledger_items` | 以只读或短事务异步消费前后台落库数据，提供全局态势观测、经验/Playbook Diff 审批飞轮、意图提取与账本对账。**与前台回合完全解耦，零阻塞影响**。 |

### 1.2 层级之间的受控契约

1. **前台总秘书 → 后台业务小 Leader（单跳受控委派）**
   - 前台总秘书仅在认证操作者的直接回合调用 `looper_delegate(to_manager_id, subject, brief)`，写入 `employee_collab_requests`（`collab_kind='handoff'`、`hop_depth=0`），并以新 `correlation_id` 异步唤醒目标小 Leader（不污染操作者聊天记录、不抢占前台 SSE 流）；小 Leader 禁止再次调用 `looper_delegate`（单跳防环）。
2. **业务小 Leader / 秘书 → 后台 Project 任务（解耦调度，单向契约）**
   - 通过经 `ManagerOps` 校验的 `looper_*` 平台工具（`looper_task_create`、`looper_task_control`、`looper_task_instruct`、`looper_task_update`、`looper_task_gate_reply`）先落 PostgreSQL 事务，再发 `MessageBus` 唤醒信号；小 Leader 创建的任务自动携带原会话 `origin_thread` / `origin_reply_route`，且 `PlannerAgent` 启动时自动按任务内容加载该小 Leader 命中的 `manager_playbooks`。
   - **门禁原话保真契约**：`looper_task_gate_reply` 强制校验只传递用户本轮原话（或逐字子串 `excerpt`），严禁将模型改写文本送入 `task_user_gate_messages`。
3. **后台执行面 → 前台会话（持久事件驱动，单向回传）**
   - **门禁阻断**：技术骨干 `PlannerAgent` 只写 `task_user_gates`；`GateCourier` 每 2s 轮询并按任务锚定路由推交互卡片回原会话。
   - **终态汇报**：`TaskRouter` 转发 `GOAL_STATUS` 落表 `manager_events`；`CompletionService` 聚合触发 `COMPLETION_DUE` 唤醒原会话执行只读 `[COMPLETION]` 汇总，失败或超时无损回退确定性代码通知（`CHAT_NOTICE`）。
   - **实时进度观测**：通过 `Broadcaster`（SSE）向工作台/移动端推送；聊天流中通过 `WorkDelegationCapsule` 将委派与任务配置折叠为单行轻量胶囊。

### 1.3 分层架构全景图

```mermaid
flowchart TD
    subgraph Ingress["外部渠道与接入层 (Ingress)"]
        U_Web["Web / Desktop 工作台 (HTTP + SSE)"]
        U_Mob["Mobile / Remote Relay (Device Bearer / HTTPS)"]
        U_Lark["Lark 长连接 (protobuf Frame)"]
        U_TG["Telegram Bot (Long Polling)"]
        U_CLI["loopercli / API Client (lpc_ Token)"]
    end

    subgraph FrontDesk["L1 前台总秘书 (Front-Desk Executive Secretary)"]
        GR["Global Message Router (R0-R4 / legacy_bot)"]
        SR["SessionRouter + ManagerSession (main / operator / client / group / dm)"]
        MGR["ManagerAgent: manager (前台总秘书 + MidTurnInputs)"]
        OPS["ManagerOps (looper_delegate / looper_task_* 权限校验)"]
        OGW["OutboundGateway + Outbox (channel_outbox + 限速/熔断)"]
    end

    subgraph DomainLeaders["L2 后台业务小 Leader (M:N 与 Project 解耦)"]
        DL["Domain Leader: manager-<domain> (领域 SOUL + Playbooks + EntityWatch)"]
    end

    subgraph BackOffice["L3-L5 后台攻坚与施工面 (技术骨干 / 资深架构师 / 施工队)"]
        TR["TaskRouter (task-router 跨多 Project 生命周期调度)"]
        PLN["技术骨干 PlannerAgent (planner-task_id DAG 规划 + 继承领域 Playbook)"]
        ADV["资深架构师 Advisor / NoProgressAdvisor (关键关卡 & 无进展破局会诊)"]
        WP["一线施工 WorkerPool (host_admission + step_workspaces + Reviewer)"]
        ROOM["AgentRoom + Consult + Subagents (任务内协作)"]
        GC["GateCourier + CompletionService (门禁与终态回传)"]
    end

    subgraph Storage["共享持久状态与事件总线"]
        BUS["MessageBus (内存 asyncio.Queue + JSONL Journal)"]
        PG["PostgreSQL (chat_* / tasks / task_* / room_* / manager_events / channel_outbox)"]
        SSE["Broadcaster (SSE 环形缓冲区 + Last-Event-ID)"]
    end

    subgraph AsyncLayer["观测与旁路异步消费层 (Async Consumers)"]
        MEM["memory_closeout + MemoryDraftService"]
        INT["IntentRecognitions + intent_rule_engine"]
        LDG["LedgerReconciler (ledger_items / ledger_events)"]
        OBS["Dashboard 概览 / Message stream / Metrics"]
    end

    U_Web --> GR
    U_Mob --> GR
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

    OPS -->|"分支 B1: looper_delegate (employee_collab HANDOFF)"| DL
    DL -->|"自主选定一个或多个 Project 派单"| PG
    DL -->|"TASK_START / TASK_CHANGE"| BUS
    OPS -->|"分支 B2: 直派任务 + TASK_START / GATE_MESSAGE"| PG
    OPS --> BUS
    BUS --> TR
    TR --> PLN
    PLN <-->|"checkpoint / no_progress 跨模型会诊"| ADV
    PLN --> PG
    PLN -->|"WORK_ITEM / VERIFY_REQUEST"| BUS
    BUS --> WP
    WP <--> ROOM
    ROOM -->|"ROOM_MESSAGE (30s 聚合)"| PLN
    WP -->|"WORK_RESULT / VERIFY_RESULT"| BUS
    BUS --> PLN
    PLN -->|"GOAL_STATUS"| TR

    PG --> GC
    GC -->|"门禁卡片 / COMPLETION_DUE / CHAT_NOTICE"| OGW
    GC -->|"COMPLETION_DUE"| BUS

    PG --> SSE
    SSE --> OBS
    PG --> MEM
    PG --> INT
    PG --> LDG
```

---

## 2. 端到端时序图与数据流图

### 2.1 端到端通信时序图（从消息入站到后台执行与结果回传）

```mermaid
sequenceDiagram
    autonumber
    actor User as 用户 (Web / Mobile / Lark / Telegram)
    participant Ch as Channel Adapter & Global Router
    participant Bus as MessageBus (JSONL Journal)
    participant Mgr as ManagerAgent & SessionRouter
    participant DB as PostgreSQL
    participant TR as TaskRouter
    participant Pln as PlannerAgent
    participant WP as WorkerPool (Worker / Reviewer)
    participant Room as AgentRoom / Consult / Subagents
    participant Back as GateCourier & CompletionService
    participant Out as OutboundGateway (channel_outbox)

    User->>Ch: 发送消息 (私聊 / 群聊 @提及 / Web SSE)
    Ch->>Ch: 鉴权 / 准入检查 / Global Router (R0-R4) 选定目标管家
    Ch->>Bus: publish(USER_MESSAGE) 并持久化 journal.jsonl
    Bus->>Mgr: subscribe(settle=False) 投递至目标 Manager
    Mgr->>Mgr: SessionKey 路由 + 入站合并 / MidTurnInputs 中途插话检查
    Mgr->>DB: 写入 chat_messages / chat_threads，加载上下文与防注入围栏

    alt 分支 A：前台直答闭环 (问答 / 查状态 / 查记忆与线索)
        Mgr-->>Bus: publish(STATUS_UPDATE 瞬态流式增量，不写 journal)
        Mgr->>Bus: publish(AGENT_REPLY)
        Bus->>Out: 出站网关限速/熔断/幂等发送 (或 Web SSE answer.final)
        Out-->>User: 返回最终回复并 settle 总线消息
    else 分支 B：向后台派发任务或干预运行中任务
        Mgr->>DB: looper_task_create(start=true) 事务写入 tasks (记录 origin_channel_id / origin_thread)
        Mgr->>Bus: publish(TASK_START)
        Mgr->>Bus: publish(AGENT_REPLY: 任务已创建并启动)
        Bus->>Out: 立即向用户确认任务已启动
        Out-->>User: 返回任务配置与启动回执

        Bus->>TR: TASK_START 唤醒 TaskRouter
        TR->>DB: start_ready_task + 准备任务工作区 (task_workspaces)
        TR->>Pln: 创建并启动专属 PlannerAgent (planner-<task_id>)
        TR->>Bus: publish(TASK_REQUEST) -> planner-<task_id>
        Bus->>Pln: 执行 [PLAN] 回合，产出严格校验的 DAG
        Pln->>DB: 写入 task_plans / task_steps (work / wait / gate)

        loop 步骤执行与动态修订循环
            Pln->>Bus: publish(WORK_ITEM) -> worker-pool
            Bus->>WP: host_admission 宿主机准入 + cost_holds 预算检查 + 独立 step_workspaces
            WP->>Room: 运行期按需发帖 / 离线席位 Consult / 派生只读 explorer
            Room-->>Pln: ROOM_MESSAGE (30s 聚合) 触发 [ROOM] 回合
            WP->>Bus: publish(WORK_RESULT) -> planner-<task_id>
            Pln->>Bus: 按需派发 VERIFY_REQUEST -> Reviewer -> VERIFY_RESULT
            Bus->>Pln: 执行 [DECISION] 回合 (accept / review / retry / replan / fail)

            opt 遇到用户确认门禁 (kind=gate)
                Pln->>DB: 写入 task_user_gates / task_user_gate_messages (任务状态 waiting_user)
                Back->>DB: GateCourier 每 2s 扫描未投递门禁
                Back->>Out: 推送门禁通知 / 交互卡片 (记录 task_user_gate_posts)
                Out-->>User: 收到待确认门禁
                User->>Ch: 回复门禁 (引用回复 / /gate / 工作台 / 管家转交)
                Ch->>DB: looper_task_gate_reply 逐字原话写入 task_user_gate_messages
                Ch->>Bus: publish(GATE_MESSAGE) -> planner-<task_id>
                Bus->>Pln: 执行 [GATE] 回合，更新议程或关闭门禁并恢复后续步骤
            end
        end

        Pln->>Bus: publish(GOAL_STATUS: completed / failed) -> task-router
        TR->>DB: 更新 tasks 终态、清理工作树、停止 PlannerAgent
        TR->>Bus: 转发 GOAL_STATUS -> 原 Manager
        Mgr->>DB: 写入 manager_events (保留确定性代码通知作回退)
        Back->>Bus: CompletionService 扫描到期批次，publish(COMPLETION_DUE)
        Bus->>Mgr: 按 origin_thread 路由并执行只读 [COMPLETION] 汇总回合
        Mgr->>Out: 经 OutboundGateway + proactive_deliveries 投递汇总结果
        Out-->>User: 收到任务完成汇报 (或超时回退代码通知)
    end
```

### 2.2 数据与事件流向图（核心状态表与旁路消费拓扑）

```mermaid
flowchart TD
    subgraph ChatStore["前台会话与路由持久化"]
        T_CH["channel_configs / channel_chat_admissions / routing_rules"]
        T_MSG["chat_messages / chat_threads / chat_message_routes"]
        T_SES["agent_sessions / manager_sessions / operator_sessions"]
    end

    subgraph TaskStore["后台任务与协作持久化"]
        T_TSK["tasks / task_requirement_versions / task_journal"]
        T_PLN["task_plans / task_steps / task_waits"]
        T_GAT["task_user_gates / task_user_gate_messages / task_user_gate_posts"]
        T_RUN["step_workspaces / step_attempts / llm_records / activity"]
        T_ROM["room_messages / room_reads / room_consults / agent_spawns"]
    end

    subgraph DeliveryStore["回传与出站持久化"]
        T_EVT["manager_events"]
        T_OUT["channel_outbox"]
        T_PRO["proactive_deliveries"]
    end

    subgraph SideStore["旁路异步消费者持久化"]
        T_MEM["memory_candidates / memory_candidate_revisions / memory_draft_lease"]
        T_INT["source_events / intents / intent_recognitions / intent_rule_executions"]
        T_LDG["ledger_items / ledger_events"]
    end

    T_CH -->|"决定目标管家与能力上限"| T_MSG
    T_MSG -->|"会话上下文 / 历史检索"| T_SES
    T_MSG -->|"looper_task_create / instruct / gate_reply"| T_TSK

    T_TSK --> T_PLN
    T_PLN --> T_RUN
    T_PLN --> T_GAT
    T_RUN <--> T_ROM
    T_RUN -->|"步骤学习与变更记录"| T_TSK

    T_GAT -->|"GateCourier 扫描"| T_OUT
    T_TSK -->|"终态写入完成事件"| T_EVT
    T_EVT -->|"CompletionService 触发汇总或代码通知"| T_OUT
    T_OUT -->|"回执与正文留痕"| T_PRO

    T_TSK -->|"任务结束 [MEMORY] 收尾 + PG LISTEN"| T_MEM
    T_MSG -->|"管家提议候选记忆"| T_MEM
    T_MSG -->|"消息流采集 / 订阅提取 / 规则准入"| T_INT
    T_INT -->|"规则确认后建任务"| T_TSK
    T_TSK -->|"task / gate / confirmation 来源映射与周期对账"| T_LDG
    T_GAT --> T_LDG
```

---

## 3. 六阶段全链路拆解（附源码路径与关键表）

### 阶段 1 — 多渠道接入与会话路由（Ingress & Routing）

**核心目标**：把异构渠道的原始输入转化为统一的 `MessageEnvelope`（`looper/agents/message.py`），在进入大模型前完成鉴权、准入控制、防注入隔离、目标管家选择与 Session 边界隔离。

1. **多渠道接入适配器**
   - **Web / Desktop 工作台**：通过 `looper/agents/http_server.py` 与 `looper/agents/v1_domains/operator_chat_streams.py` 暴露 `operator_chat.send`、`operator_chat.reply_events`（单次回复 SSE 流）与 `operator_chat.thread_events`（打开线程的持续事件流）；底层由 `WebChannelAdapter`（`looper/agents/channels/web.py`，通道 ID `channel-web`）与总线桥接，支持流式事件 `answer.delta`、`answer.final`、`turn.started`、`agent.phase`、`agent.tool`、`task.event`、`chat.message`、`heartbeat`。
   - **Mobile 与 Remote Relay**：通过 `looper/agents/mobile_auth.py`、`looper/agents/v1_domains/mobile_devices.py`（配对模式 `both` / `direct` / `relay`）和 `looper/agents/v1_domains/remote_access.py`（`looper/relay/client.py`）接入；设备凭据落在 `mobile_devices` 表，远端访问强制 HTTPS，且在 `Broadcaster`（`looper/agents/broadcast.py`）中按 `device_id` 跟踪连接，设备吊销时立即断开所有活跃 SSE 流。
   - **Lark**：由 `looper/agents/channels/lark_stream.py` 维护 WebSocket 长连接与 protobuf `Frame` 编解码（支持消息事件与 3 秒超时窗口内的 `card.action.trigger` 交互卡片回调），由 `looper/agents/channels/lark.py` / `lark_bot.py` 处理入站去重、引用消息解析（`lark_quote.py`）与附件下载。
   - **Telegram**：由 `looper/agents/channels/telegram.py`（`TelegramChannelAdapter`）通过长轮询接收消息，按发送者白名单（`allowlist.py`）过滤未授权消息，私聊入站即时加 👀 表情回执，并将 `message_id` / `reply_to_message_id` 放入 `channel_context`。
2. **HTTP 凭据解析顺序**（`looper/agents/http_server.py`、`looper/agents/operator_auth.py`）
   - `Access.OPERATOR` 路由：检查 `_is_operator`——仅允许**本机直连的 Operator Bearer Token** 或**有效的浏览器 Session Cookie**（任意来源）。
   - `Access.AGENT` 路由：严格限制本机访问（`local=True`）。
   - `Access.CLIENT` 路由（`/api/v1/*`）按确定顺序解析主体（`Principal`）：
     1. **Mobile Device Bearer Token**（`mobile_auth.is_device_bearer`）：先校传输层安全（远端强制 HTTPS），再查 `mobile_devices` 表，映射为带 `device_id` 与 `device_scope`（可只读限制）的 operator 主体；
     2. **只读记忆检索凭据**（`lmr_` 前缀）：仅限本机直连且严格放行 3 个检索只读端点（`operator_auth.RETRIEVAL_READS`）；
     3. **`_client_principal` 回落**：先查 `_is_operator`（本机 Operator Token 或浏览器 Cookie）；否则校验本机直连的 API Client Bearer Token（`lpc_` 前缀，查 `api_clients` 表），映射为受限 `client` 主体。
3. **入站合并与防注入围栏**
   - **入站消息合并（Inbound Coalescing）**：开启 `inbound_coalesce` 时，`SessionRouter._collect_coalesced`（`looper/agents/tiers/manager_routing.py`）对同一来源短时间连续发来的普通文本消息做有界合并（最多 `MAX_COALESCE_MESSAGES = 5` 条），减少碎片化回合，且在会话退休或停服时将未消费消息归还队列防丢。
   - **防提示词注入围栏（Untrusted Fence）**：`looper/agents/untrusted.py` 在 `untrusted_fence.enabled` 开启时（以及所有 `scoped` 群会话强制开启），将外部内容按强类型 `Source`（`group_message`、`direct_message`、`quote`、`attachment`、`lead`、`message_stream`、`journal`、`gate_message`、`supplement` 等）包裹在 `<untrusted source="..." ...> ... </untrusted>` 中，转义内部伪造闭合标签并剥离 `@` 标记，配合 `LEAD_LINE` 明确声明其为数据而非指令。
4. **全局消息路由（Global Message Routing）**（`looper/agents/channels/chat_routing.py`、`looper/agents/v1_domains/global_routing.py`、`looper/agents/chat_router_role.py`）
   - 每个机器人渠道支持两种 `routing_mode`（`channel_configs` 表）：默认 `legacy_bot`（按机器人归属 + 显式 `manager_chat_bindings` / 聊天管家池路由），或切换为 `global_router`（由 `channel_chat_admissions` 解耦群聊准入策略与目标管家，支持 `mention_only` / `ambient` / `off`）。
   - 在 `global_router` 模式下，`resolve_global_route` 按 **R0 → R4 流水线**路由至目标管家（默认统一数字员工 `manager` 或场景管家 `manager-<key>`）：
     - **R0 硬裁剪**：在任何规则或模型可见之前，剔除停用/已删/`routing_mode='off'` 以及非操作者不可见的 `access_scope='operator_only'` 管家；
     - **R1 显式点名**：解析行首 `#alias` 或 `/as <alias>`（覆盖所有 R0 合格管家，含 `explicit_only`）；
     - **R2 确定性规则**：按 `(priority ASC, id ASC)` 匹配 `routing_rules`（支持 `route_to`、`narrow_pool`、`ignore`，绝不绕过 R0）；
     - **R3 线程/引用/门禁亲和**：查询 `chat_message_routes` 与门禁绑定记录，将回复续接到原管家；
     - **`/stop` 快路径**：非 ambient 触发时优先导向当前正在运行的管家；
     - **R4 意图路由**：调用无工具 `chat_router`（`chat_router_role.py`），对 `ambient` 群消息施加滑窗限流（`AmbientRateLimiter`）与置信度阈值门控；异常或低置信度时实行差异化兜底（私聊/@提及 fail-open 至默认管家，ambient 群消息 fail-closed 静默忽略），并可经 `routing.simulate` 干跑验证、写入 `chat_routing_events`。
5. **`SessionKey` 会话隔离与常驻容量池**（`looper/agents/session_routing.py`、`looper/agents/tiers/manager_routing.py`）
   - 到达管家后，消息被映射到强类型 `SessionKey`：
     - `main`：默认主会话（工作台默认会话与操作者私聊）；
     - `operator:web:op-<32hex>`：工作台命名操作者会话（`operator_sessions` 表，1:1 绑定服务端生成的 `op-` 线程，支持独立历史、Profile 与归档）；
     - `client:api:<client_id>`：API Client 专属隔离会话（无论路由开关均强制隔离，仅开放 `session_visibility.CLIENT_TOOLS` 4 个受控任务工具，不接触操作者上下文）；
     - `group:<channel_id>:<chat>`（以及 `scoped` 场景管家下的 `group:<channel_id>:<chat>~<16hex>` 能力指纹会话）：群聊隔离会话；开启操作者画像（`manager.profile.enabled`）时，即使路由关闭也会强制隔离群聊（`GroupIsolation.ISOLATED`）；
     - `dm:<channel_id>:<chat>`：路由开启时其他允许发送者的私聊会话。
   - **常驻进程池管理**：`ResidentPool` 按 `manager.sessions.max_resident`（默认 2，单管家）或 `manager.sessions.max_resident_total`（默认 6，`scoped` 全局上限）准入常驻进程；满额时淘汰最久未活跃的空闲非 `main` 会话（保留 session ID 下次恢复），全忙时最多等待 `RESIDENT_WAIT_SECONDS`（60 秒）后返回 `resident_busy`，`main` 永不等待也不被淘汰。

---

### 阶段 2 — 前台数字员工决策与消费分流（Digital Employee Turn）

**核心目标**：持久化对话记录、按会话串行执行决策回合、支持运行中插话纠偏，并将用户请求分流为「前台直答闭环」或「后台任务派发 / 干预」。

1. **消息与会话落库**
   - 用户与助手消息通过 `looper/db/chat.py`（`save_message` / `save_channel_message`）以 `(session_id, message_id)` 幂等写入 `chat_messages` 与 `chat_threads`（包含 `manager_session`、`sender_kind`、`sender_name`、`entry_kind`、`delivery_failure`）。
   - `main` 的运行时 session 状态存于 `agent_sessions`，其余隔离会话存于 `manager_sessions`，命名工作台会话元数据存于 `operator_sessions`，API 会话存于 `api_sessions`。
2. **会话级 Turn 锁、双车道与中途插话**
   - `SessionRouter._work` 为每个活跃 `SessionKey` 维护独立 worker 协程与 `_Queues`：不同会话并发执行，同一会话内严格有序；开启 `manager.lanes.enabled` 时拆分为 `interactive` 与 `background` 双 FIFO 车道，用户消息可抢占排队的完成汇报并在支持中断的 Runtime 上打断后台完成回合。
   - **中途插话（Mid-Turn Input / Steer）**：`looper/agents/mid_turn_input.py`（`MidTurnInputs`）与 `looper/agents/v1_domains/mid_turn_steer.py` 控制三种模式 `MidTurnMode`（`off` / `on_demand` / `all`）。在 `on_demand` 下仅携带 `delivery=steer` 的消息可并入当前运行中的用户回合；每次回合最多并入 `MAX_MERGED = 3` 条操作者消息（排除斜杠命令、附件、引用、门禁/意图回复与待确认态）。一旦成功写入底层常驻进程 stdin，立即调用 `bus.mark_consumed(envelope, turn_id)` 在总线日志打标，防止服务重启后被重复执行。
3. **上下文拼装与能力边界**
   - `ManagerAgent`（`looper/agents/tiers/manager.py`）结合 `manager_turn_context.py`、`manager_persona_context.py`、`state_view.py` 拼装本轮提示词：
     - `full_capability` 会话（`main` 与 `operator`）可见项目列表、就绪任务、开放门禁、操作者画像、目标与待确认提示，拥有完整 `looper_*` 工具集（通过专属 MCP 凭证与当轮 `TurnToken` 绑定）。
     - 受限会话严格受 `session_visibility.py` 静态白名单约束（`CLIENT_ALLOWLIST`、`NON_MAIN_ALLOWLIST`、`SCOPED_CHAT_ALLOWLIST`、`OPERATOR_GROUP_INPUTS`），未列入的工具在解析参数前即拒绝，且强制要求 Runtime 声明支持 `platform_tools` 启动模式。
4. **两条消费分支**
   - **分支 A — 前台直答闭环**
     - 适用于普通问答、状态巡检（`looper_overview`、`looper_tasks(action=list|get|room)`）、记忆/知识库读取（`ops/manager_vault.py`）、线索检索（`ops/leads.py`）或历史会话搜索（`ops/session_search.py`）。
     - 生成过程中流式文本与阶段事件以 `STATUS_UPDATE`（瞬态，不落盘 journal）实时推送；结束后发布 `AGENT_REPLY`，经 `WebChannelAdapter` SSE（`answer.final`）或 `OutboundGateway` 发回原渠道，并在投递后 `settle_handled` 确认消费。
   - **分支 B — 向后台派发 / 干预**（`looper/agents/ops/tasks.py`）
     - **`looper_task_create(start=true)`**：调用 `create_task_core` 在单个数据库事务中写入 `tasks`（若新建项目需先经过 `needs_confirmation` 二次确认）。创建时持久化完整回传锚点：`origin_channel_id`、`origin_thread`（Web 会话线程 ID）、`origin_reply_route`（Lark/Telegram 原聊天与 `reply_to` / `reply_in_thread`）、`origin_session`、`manager_id`、`client_id`、`correlation_id`。当操作者私聊/工作台回合传入 `start=true` 时，直接调用 `start_ready_task` 发布 `MessageType.TASK_START` 到 `MessageBus` 唤醒 `TaskRouter`。
     - **`looper_task_instruct` / `looper_task_update`**：将补充说明写入 `task_journal`（`kind='supplement'`）或将新需求写入 `task_requirement_versions`，随后向 `planner-<task_id>` 发布 `MessageType.TASK_CHANGE` 唤醒运行中的 `PlannerAgent`。
     - **`looper_task_gate_reply`**：通过 `_relayed_text` 强制校验只抽取用户原话或逐字 `excerpt`，调用 `gate_service.post_message` 写入 `task_user_gate_messages`，再发布 `MessageType.GATE_MESSAGE` 唤醒目标 `PlannerAgent`。
     - **`looper_task_control`**：通过 `control_task` 发布 `TASK_START` / `TASK_STOP` / `TASK_RESTART`（支持 `continue` / `start_over` / `at_cap`）/ `TASK_CANCEL` 驱动后台任务状态流转。

---

### 阶段 3 — TaskRouter 与 Planner 编排循环

**核心目标**：为每个启动的任务拉起独立、可恢复的编排大脑，维护步骤 DAG，并将可执行工作派发给执行池。

1. **`TaskRouter` 任务生命周期调度**（`looper/agents/tiers/task.py`，地址 `task-router`）
   - 订阅 `task-router` 队列，通过 `_state_lock` 串行处理 `TASK_REQUEST`、`TASK_START`、`TASK_RESTART`、`TASK_STOP`、`TASK_CANCEL`、`TASK_ACCEPTED`、`GOAL_STATUS`。
   - 收到 `TASK_START` 时在 `project_dispatch` 保护下原子抢占就绪任务（`db_tasks.start_ready_task`），调用 `task_workspaces.prepare` 准备任务工作区（原地目录或独立 git worktree 分支 `looper/<task_id>/task`），随后实例化并启动专属 `PlannerAgent`（`planner-<task_id>`），排空旧残留队列后发布 `TASK_REQUEST`（重启恢复场景通过 `resume_tasks` 发布 `TASK_RESUME`）。
   - 任务进入终态（`completed` / `failed` / `stopped` / `cancelled`）时，负责更新 `tasks` 状态、调用 `task_workspaces.finish` 清理 worktree（保留分支供人工合入）、停止 `PlannerAgent` 进程、触发 `on_task_end`（供定时任务记录运行结果），并将 `GOAL_STATUS` 转发回所属管家（若所属场景管家已停则回落至默认 `manager`）。
2. **`PlannerAgent` 编排与协议校验**（`looper/agents/tiers/planner.py`、`looper/agents/tiers/planner_protocol.py`）
   - 每个任务一个常驻只读 `PlannerAgent`（默认运行在任务目录，禁止直接修改业务文件；通过 `ops/planner.py` 持有本任务专属 MCP 凭证，可在项目允许范围内选择 Worker/Reviewer Profile、调整并发或定义 `task_roles`）。
   - 系统提示每回合动态拼装：Harness 层 + 角色提示 + 项目背景与按需挂载的知识索引（`project_documents` 写入只读目录并通过 `--add-dir` 挂载）+ 项目经验注入（`memory_lesson_injection.py`）+ 任务段（含 `task_requirement_versions` 与 `task_journal` 增量视图）+ 严格回复契约。
   - **支持的规划回合类型**：
     - `[PLAN]`：拆解需求为有向无环图（`task_plans` / `task_steps`）；
     - `[DECISION]`：消费 Worker/Reviewer 回执，作出 `accept` / `review` / `retry` / `replan` / `fail` 决策（支持 critical step 顾问 `checkpoint`）；
     - `[CHAT]`：消费 `TASK_CHANGE`（补充指令或需求修订），可回复并执行 `none` / `forward`（转发至运行中 Worker）/ `add_steps` / `replan`；
     - `[GATE]`：消费 `GATE_MESSAGE`，更新门禁议程或关闭门禁并将结论作为 `via='gate'` 补充写入同一事务；
     - `[WAIT]`：处理外部等待条件（`task_waits`）的超时或用户取消；
     - `[ROOM]`：消费经 30 秒聚合的 `ROOM_MESSAGE`（成员向 Planner 提问或系统升级告警）；
     - `[SUPERVISE]`：按项目监督间隔（默认 300 秒）巡检运行中 Worker，防漂移或卡死。
   - **DAG 步骤类型（`planner_protocol.py`）**：
     - `kind="work"`：可执行工作步骤，可配 `review=true`（内置 Reviewer）及自定义多阶段 `review_role_key` 评审（必选评审必须通过，建议型评审意见交决策参考）；
     - `kind="wait"`：异步条件等待（如等待 GitHub PR 变化），不占 Worker 槽位，落表 `task_waits`，就绪后由代码自动校验推进；
     - `kind="gate"`：用户确认门禁，依赖满足即打开并置任务为 `waiting_user`，落表 `task_user_gates`，空等超 `GATE_IDLE_STOP_SEC`（900 秒）自动休眠 Planner 常驻进程并在下次消息到来时 `--resume` 唤醒。
   - **协议兜底**：所有回合输出末尾必须包含唯一合法 JSON 块，不合规则自动触发一次修复回合；规划仍失败则任务 fail-closed 失败，决策仍失败则回退到步骤自身的确定性结论。

---

### 阶段 4 — Worker ⇄ Reviewer 执行、AgentRoom 协作与子智能体

**核心目标**：在资源、预算与文件隔离约束下并发执行步骤，提供结构化任务内通信，并将可验证产物与结论回传 Planner。

1. **宿主机准入、账号槽位与花费熔断**
   - **主机级准入**（`looper/agents/host_admission.py`）：位于账号槽位之前，支持 `off` / `observe` / `enforce`（配置键 `engine.host_admission.mode`）。基于 `load_per_cpu`、可用内存、容器 VM 内存/swap、控制面围栏（`fenced`）与按车道并发上限（`Lane.BACKGROUND` 与 `Lane.USER_TASK` 区分滞回阈值）保护宿主机。**只限制 Worker/Reviewer/验收/等待命令等重型启动，绝不阻塞 Manager、Planner、Consult 或路由循环**。
   - **并发槽与预算熔断**：通过 `WorkerPool._slots` 强制执行单任务 Worker/Reviewer 并发上限与账号池准入（`admission.py`）；通过 `looper/agents/cost_holds.py`（`cost_holds` 表，覆盖 `task` / `schedule_day` / `role_day` / `global_day` / `schedule` 作用域）在触达花费上限时挂起任务（状态 `awaiting_budget`）并向操作者发起放行确认与移动推送。
2. **独立工作区与异构 Runtime 执行**（`looper/agents/tiers/worker.py`、`looper/agents/step_workspaces.py`）
   - `WorkerPool`（地址 `worker-pool`）监听 `WORK_ITEM`、`VERIFY_REQUEST`、`WORKER_INPUT`、`KILL_WORK`。
   - 并行步骤可分配独立 git worktree 工作区（`step_workspaces` 表），验收通过后由 Planner 合并回任务分支；执行引擎通过统一 `runtimes` 适配层支持 Claude Code、Codex、Grok、OMP、pi、DSH、Cursor Agent 及 ACP Reviewer 等多种 Runtime。
   - 每次执行记录持久化至 `llm_records`、`step_attempts`、`step_check_runs`、`activity`；在计划内平滑重启时支持 `kept_run` 机制，允许新服务进程重新接管（`adopt`）尚未退出的运行中 Worker。
   - Worker 完成遵循严格三条件验收：进程正常结束（非 max-turns 截断）+ 末尾 JSON 报告 `status="completed"` + 声明的 `changed_files` 存在且 `deleted_files` 已删除；Reviewer 必须给出显式布尔 `passed`。
3. **任务内三种协作机制**
   - **AgentRoom 任务协作室**（`looper/agents/room.py`、`looper/agents/ops/room.py`）
     - 数据表：`room_messages`、`room_reads`、`room_watches`。
     - 席位命名：`planner` 与 `<role>@<step_key>`（如 `worker@s2`、`backend_rd@s2`、`reviewer@s2`）。
     - **代码强制权限矩阵（`check_scope`）**：基于调用方 MCP Token 判定身份，绝不信任模型自报。工作席位可向其他工作席位、角色、Planner 或 `all` 发消息（`info` / `question` / `answer` / `interface` / `announce`），但**禁止主动私联或游说 Reviewer**（仅允许用 `reply_to` 回答 Reviewer 向其提出的 `question`）；Reviewer 只能向工作席位或 Planner 提问/答复 Planner，且其全部问答默认抄送 Planner（`cc_planner=true`）。
     - **投递与防风暴机制**：Claude Code 运行中席位通过 `WorkerPool.remind` 在工具调用间隙直接注入有界 `[Looper room]` 提醒；其他 Runtime 通过 `looper_room_inbox` 拉取。发给 Planner 或触发系统升级（如两席位往复超过 `room_ping_pong_rounds`、接口在离线席位读取后变更、房间消息达上限）的消息经 `ROOM_BATCH_SECONDS`（30 秒）聚合后以 `ROOM_MESSAGE` 唤醒 Planner 执行 `[ROOM]` 回合。
   - **离线席位顾问会诊 Consult**（`looper/agents/consult.py`，`room_consults` 表）
     - 当某席位向一个已结束步骤（`Presence.OFFLINE`）发 `question` 时，`ConsultService` 只读 fork 该席位上次运行的 session（如 Claude Code `--resume <id> --fork-session`）并在 `CONSULT_CONTRACT` 约束下作答，答案以 `via='consult'` 回写 `room_messages`。
     - 受单任务次数（`room_consults_per_task`）、单次花费（`room_consult_budget_usd`）、超时（`room_consult_timeout_seconds`）与 20 轮上限约束；若 Runtime 不支持、缺精确计价、修改了临时检出目录或超限，则丢弃答案并按 `FallbackReason` 自动升级给 Planner。
   - **有界只读探索子智能体 Subagents**（`looper/agents/subagents.py`，`agent_spawns` 表）
     - 仅运行中的 Planner 与 Worker 可在项目开启 `subagents="on"` 时按幂等键 `key` 派生只读 `explorer` 子任务（禁止 `explorer` 嵌套派生，路径严格校验在父工作目录内）。
     - 准入在任务行锁事务中预留配额（默认单 run 最多 4 个、单 task 最多 20 个、单次与任务子任务总预算封顶），结果按 `Delivery`（`tool` / `room` / `turn`）返回或以 `SPAWN_RESULT` 写入 `room_messages`。
4. **回执驱动下一轮编排**
   - Worker / Reviewer 完成后，通过 `MessageBus` 向 `planner-<task_id>` 发布 `WORK_RESULT` / `VERIFY_RESULT`，触发 Planner 进入 `[DECISION]` 回合，循环推进直至全部步骤完成或任务终结。

---

### 阶段 5 — 后台反向回传与出站网关（Feedback & Outbound）

**核心目标**：确保后台产生的门禁阻塞、花费挂起与任务终态，在服务重启、渠道限流或下游抖动情况下仍能准确路由回原会话且不重复发送。

1. **待确认门禁回传**（`looper/agents/gate_service.py`、`looper/agents/gate_courier.py`）
   - Planner 与 `GateReminders`（每 5 分钟检查超时未答门禁）只写 `task_user_gates` 与 `task_user_gate_messages`。
   - `GateCourier` 每 `POST_CHECK_SEC`（2 秒）拉取最多 50 条未投递门禁消息，通过 `task_gate_chat` / `gate_chat` 解析目标聊天（优先级：Web 命名会话线程 → 定时任务配置的通知目标 → 原始 Lark/Telegram 聊天 → 系统配置 `user_gates.dashboard_target`）。
   - 投递前对接 `proactive_delivery` 策略层：门禁首次打开与首次提醒标记为 `Urgency.BLOCKING`，豁免夜间静默与日发送上限；第二次及后续提醒降为 `NORMAL`。支持通过 `card_actions.gate_card` 渲染带选项按钮与「结束讨论」按钮的交互卡片。
   - 投递成功后将外部平台消息 ID 写入 `task_user_gate_posts`；用户在原渠道直接引用回复该消息（或使用 `G-<gate_id>`、`/gate`）时，`gate_routing.py` 可精准反查并送回对应门禁。失败时按 `(120s, 480s)` 重试最多 3 次，期间阻塞该门禁后续消息保序。
2. **任务终态回传与汇总**（`looper/agents/completion_events.py`、`looper/agents/completion_service.py`）
   - 管家收到 `TaskRouter` 转发的 `GOAL_STATUS` 后，先将终态事实与确定性代码通知（`fallback`）持久化至 `manager_events`。
   - `CompletionService` 每 `TICK_SECONDS`（5 秒）并响应 `completion_events.poke()` 扫描：
     - 超时等待（`QUEUE_SECONDS`）的批次自动回落为确定性代码通知；
     - 处于 `sending` 超过 `SENDING_STALE_SECONDS` 的记录标为 `uncertain`，防重复发送；
     - 到期批次按 `(manager_id, channel_id, chat)` 发布 `MessageType.COMPLETION_DUE` 唤醒目标管家（间隔至少 `RESEND_SECONDS` = 30 秒）。
   - 管家认领事件后，由 `SessionRouter.completion_route` 根据任务的 `origin_thread` 定位原会话：
     - 若原工作台命名会话仍活跃，则在原命名会话回答；若已归档，安全回落至 `main` 并附带 `ARCHIVED_ORIGIN_NOTE`；
     - 在 `manager.completion_turns = dm_only`（默认）且属于操作者私聊/工作台会话时，执行限时 `TURN_SECONDS`（120 秒）的只读 `[COMPLETION]` 回合汇总结果，并由代码附加任务链接；
     - 若是群聊、API Client 会话、非操作者私聊（`session_allowlist`）、管家已停（`manager_off`）或汇总回合失败/超时，则无损回退到已持久化的 `CHAT_NOTICE` 确定性通知。
3. **出站网关与可靠发件箱**（`looper/agents/channels/outbound.py`、`looper/agents/channels/proactive.py`）
   - **`Gateway`（限速与熔断）**：按 `(event_loop, app_id)` 共享 `TokenBucket`（`send_qps` 与 `write_qps`）、`max_in_flight` 并发槽、编辑防抖（`edit_interval_seconds`）与三态熔断器 `Breaker`（30 秒内失败 5 次打开熔断 60 秒，半开探针恢复；4xx 业务拒绝视为平台可达不触发熔断）。
   - **`Outbox`（持久化发件箱 `channel_outbox`）**：
     - 发送前以 `idempotency_key`（1–50 字符）幂等落表，支持状态机 `pending` → `sending` → `sent` / `failed` / `uncertain` / `superseded`；
     - 平台发送前的最后一道闸门调用 `authorize_send()`，核验 `(task_id, run_no)` 未被撤销且任务未重启/停止，防止旧 run 过时通知发出；
     - 结合 Lark 3600 秒 `uuid` 去重窗口（`KEYED_DEDUPE_WINDOW`）与 900 秒总投递截止时间（`DELIVERY_DEADLINE`），重启时由 `channel_outbox.recover` 自动恢复未终结行；
     - 主动通知同时由 `proactive.py` 将发送正文（截断至 32 KiB，保留 14 天）与回执（保留 90 天）记录到 `proactive_deliveries`，支撑 `proactive_sends.list` 诊断与回复率统计。

---

### 阶段 6 — 旁路异步消费者（Memory / Intents / Ledger）

**核心目标**：对前后台沉淀的对话记录、任务日志与消息流做异步提炼、自动化识别与状态对账，**全程独立于前台回复路径，零阻塞影响**。

1. **记忆收尾与异步起草**（`looper/agents/memory_closeout.py`、`looper/agents/memory_draft_service.py`）
   - **种子来源**：
     - 任务终结时，若全局记忆写入、任务来源开关及项目 `memory_closeout='on'` 均开启，`memory_closeout.run` 在 Planner 侧执行一次 `[MEMORY]` 收尾回合，将 `task_journal` 强制用 `<untrusted source="journal">` 围栏包裹后提取最多 5 条 `lesson` / `project` 候选写入 `memory_candidates`（带 `J` 日志证据引用与敏感词过滤）；
     - 前台管家也可通过 `looper_memory_propose` 从对话或线索中提议候选记忆。
   - **异步起草服务**：`MemoryDraftService` 通过 PostgreSQL `LISTEN looper_memory_draft`（断连自动降级为 10 秒轮询）拾取 `state='drafting'` 的候选；短事务持有咨询锁与 `memory_draft_lease` 租约，核对每日起草预算后在无锁状态下调用 `memory_draft_role` 检索相关已开/已拒候选并生成 `memory_candidate_revisions`（含目标路径与 diff 统计），冲突目标写入 `memory_draft_waits` 等待。**绝不自动改写知识库**，必须等操作者在 `Memory 记忆` 页面确认对应版本哈希后才落盘。
2. **意图识别与规则引擎**（`looper/agents/intent_recognition.py`、`looper/agents/intent_rule_engine.py`）
   - **消息流与意图提取**：外部聊天消息先经采集器沉淀到 `source_events` / `source_chats`（独立于前台对话 `chat_messages`）。定时订阅或按需触发的 `IntentRecognitions`（单次上限 2,000 条消息、$1 预算封顶与 24 小时日上限，写 `intent_recognitions` 表）分批调用 `processor.intent_recognition` 提取开发需求至 `intents` 表，并在结束后向操作者推送摘要。
   - **意图规则引擎**：开启后，`intent_rule_engine.py` 对识别出的候选执行外部事实验证（`intent_rule_verifier.py`）并在事务外完成远端探查，再按严格锁序进入短事务做版本指纹校验与幂等准入（`intent_rule_work`、`intent_rule_executions`、`intent_rule_hits`），按已授权的项目与工作流契约自动建任务或推送确认卡片。
3. **事项账本与周期对账**（`looper/db/ledger.py`、`looper/agents/ledger_reconciler.py`）
   - **账本模型**：`ledger_items` 与只追加的 `ledger_events` 统一收纳两类条目——自建事项（`pending` / `decision` / `work_item`）与来源事项（实时映射 `task`、`gate`、`confirmation` 的源状态）。
   - **权限防越权**：数据库约束与应用层 `PERMISSIONS` 共同保证：`confirm` / `close` / `cancel` / `supersede` / `reopen` / `amend` 仅允许操作者本人（`actor.kind='user'`）执行，模型中继（`relayed`）只能 `add` 自建项或 `note` 备注。
   - **异步对账**：`LedgerReconciler` 每 30 秒检查 `ledger.enabled`，按 `RECONCILE_SECONDS` 周期执行 `ledger.reconcile()`，自动补登事件钩子可能漏记的开放任务、门禁与待确认项。

---

## 4. 关键通信原语速查表

| 通信原语 | 传输载体与存储位置 | 典型用途 | 可靠性与顺序保障 | 重启 / 崩溃恢复行为 | 关键源码路径 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **MessageBus 内存总线 + JSONL Journal** | 进程内 `asyncio.Queue`（按 `agent_id` 分队列）+ 磁盘 `.local/agent-bus/journal.jsonl` 与 `delivered.txt` | 渠道 ↔ 管家、管家 → TaskRouter、TaskRouter ↔ Planner ↔ WorkerPool、请求-响应（`request`/`reply_to`）、主题观察/消费（`subscribe_topic`） | 非瞬态消息先 `fsync` 写 journal 再入队；`subscribe(settle=False)` 直到业务处理完才落盘 `delivered.txt`；`STATUS_UPDATE` 属 `_TRANSIENT` 不写盘以保证流式零阻塞；支持 `mark_consumed` 防中途插话重复执行 | 启动时 `MessageBus.start()` 重放所有未标记 delivered 且未 `consumed_into_turn` 的信封并做日志压缩；**发往 `planner`/`worker` 的旧消息直接丢弃**（任务恢复由 DB 状态驱动而非重放旧总线帧） | `looper/agents/bus.py`、`looper/agents/message.py` |
| **PostgreSQL 持久状态表** | PostgreSQL（`chat_*`、`tasks`、`task_*`、`room_*`、`manager_events`、`memory_*`、`intents`、`ledger_*` 等） | 所有跨回合、跨进程、跨重启的权威事实来源（对话历史、任务计划 DAG、步骤状态、门禁讨论、任务群聊、需求版本、完成事件、记忆候选、账本） | 事务 ACID + 行锁/咨询锁（如 `FOR UPDATE SKIP LOCKED`、`pg_advisory_xact_lock`）+ 唯一键幂等；所有唤醒信封遵循「**先写库、再发总线唤醒**」原则 | 服务重启后 `TaskRouter.resume_tasks` / `start_tasks`、`ConsultService.resume_all`、`CompletionService.start`、`GateCourier`、`MemoryDraftService`、`LedgerReconciler` 均以数据库状态为准重建执行 | `looper/db/*.py` |
| **实时推送通道（SSE / WebSocket / Long Polling）** | Web/Mobile：`WebChannelAdapter` + `Broadcaster`（SSE，事件 ID `<epoch>:<seq>`，500 条环形缓冲）；Lark：WebSocket protobuf 长连接；Telegram：HTTP Long Polling | 工作台流式回复（`answer.delta` / `answer.final`）、打开线程推送（`chat.message`）、任务实时活动流（`Broadcaster`）、Lark/Telegram 实时收消息与卡片回调 | `WebChannelAdapter` 队列满时保终态事件（`_TERMINAL_SSE_KINDS` 永不丢）；`Broadcaster` 非阻塞扇出，慢消费者丢帧后可通过 `Last-Event-ID` 补齐或收到 `resync_required` 触发全量刷新 | 进程重启生成新 `server_epoch`，旧 `Last-Event-ID` 触发客户端全量 resync；Web 未读完的回复仍由 `WebChannelAdapter` 落库 `chat_messages` 不丢失；Lark/Telegram 自动重连并配合收件箱去重 | `looper/agents/channels/web.py`、`looper/agents/broadcast.py`、`looper/agents/v1_domains/operator_chat_streams.py`、`looper/agents/channels/lark_stream.py`、`looper/agents/channels/telegram.py` |
| **出站网关与发件箱（Outbound Gateway + Outbox）** | 内存 `Gateway`（按 `app_id` 共享令牌桶 + 熔断器）+ PostgreSQL `channel_outbox` + `proactive_deliveries` | Lark / Telegram 回复、任务完成通知、门禁卡片与提醒、定时简报与花费确认问询 | `idempotency_key` 幂等入箱、令牌桶限速、指数退避（1/2/4/8/16s，上限 60s）、熔断器（5 次/30s 熔断 60s）、`authorize_send` 校验任务 run 未过时、主动发送正文与回执留痕 | 启动时 `channel_outbox.recover` 自动接管未终结行；Lark 在 3600s 去重窗口内可安全重试，Telegram 对已进入传输层的不确定发送标记 `uncertain` 避免重复轰炸 | `looper/agents/channels/outbound.py`、`looper/agents/channels/proactive.py`、`looper/db/channel_outbox.py` |
