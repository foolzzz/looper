# ERD：Looper `v2.19.0` — 跨 Bot 异步协作网络（Async Bot Mail、Work Items 共享状态与多 Bot 协作群）

- **状态**：已拍板待实施（Tier L3 — 含 DB Migration `2940` / `2950`、核心唤醒协议、跨端契约与零 LLM Eval CI 门禁）
- **基线版本**：`origin/main` @ `332c68d38`（紧随 Migration `2930` `browser_verification_evidence_gate.py`）
- **目标版本**：`v2.19.0`
- **关联规范与文档**：
  - [Agent System Architecture](../agent-system.md)
  - [RFC 0001: Model Uses Are Configurable](../../../rfc/0001-model-uses-are-configurable.md)（零硬编码模型/Provider 标识）
  - [RFC 0002: ACP-First & Warm Pool](../../../rfc/0002-acp-first-and-warm-pool.md)
  - [RFC 0003: Asynchronous Multi-Client Adaptation Workflow](../../../rfc/0003-async-client-adaptation-workflow.md)
  - [Wave 18: 五层研发组织模型与委派架构](wave18-secretary-domain-leader-delegation-v0.zh-CN.md)

---

## 1. 背景、第一性原理与非目标

### 1.1 现状盘点与能力缺口

基于 `origin/main`（`332c68d38`）的代码审计，Looper 当前已具备四类局部通信机制，但在**跨 Bot 异步协作**场景下仍存在结构性空白：

| 既有机制 | 实现位置 | 适用边界 | 跨 Bot 异步协作缺口 |
| :--- | :--- | :--- | :--- |
| **`room.post`（任务内 Agent Room）** | `looper/agents/room.py` | 单 Task 内部 `Planner` / `Worker` / `Reviewer` 席位通信 | 绑定单一 `task_id`，无法跨 Bot、跨 Project 或在无 Task 状态下协作。 |
| **`looper_delegate`（前台单跳委派）** | `looper/agents/ops/delegate.py` | 仅默认 `manager` 向后台领域 Bot 单跳交办（`hop_depth == 0`） | 仅前台总秘书可用；非对称单向交办，不支持同级 Bot 间自由异步问答与接力。 |
| **`looper_route_session`（会话路由转移）** | `looper/agents/ops/delegate.py` | 将整个 `<Bot, Session>` 会话所有权转移给目标 Bot（`MAX_ROUTE_HOPS = 2`） | 粒度过重：转出后原 Bot 丧失会话控制权，不适合“问完结论继续自己干”的异步协同。 |
| **`looper_session_consult`（同步会诊）** | `looper/agents/ops/delegate.py` + `employee_collab.py` | 保留原会话所有权，向同级 Bot 发起一次会诊请求 | 缺少持久化线程邮箱（Thread/Message）、缺少热重启不丢的唤醒 Outbox、缺少 reply 自动回唤发送方、缺少多 Bot 群聊室。 |

与此同时，仓库已经沉淀了三块可直接复用的高可靠底座：
1. **统一工作项（Work Items，Migration `2840`）**：`looper/db/work_items.py` 与 `looper/agents/work_items.py` 已提供 `work_items` / `work_item_events` / `work_item_links`、乐观锁 `version`、SSE 广播（`work_item.updated`）及默认关闭开关 `work_items.enabled`。
2. **安全能力交集与反循环原语**：`looper/agents/employee_collab.py` 已实现 `intersect_employee_capabilities(from_caps, to_caps)` 与 `CallerTier.WORKER` 禁止 `handoff`；`looper/agents/room.py`（PR #2704）已验证 `_CLOSING_ACK_RE` / `_ACTIONABLE_REQUEST_RE` / `_is_closing_ack_body()` 与 `_should_wake_idle_live_seat()` 防礼貌回声死循环守卫。
3. **远端执行主机注册表（Migration `2920`）**：`looper/db/migrations/remote_execution_hosts.py` 已定义 `execution_hosts(host_id TEXT PRIMARY KEY, ...)`，可直接用于跨主机就绪（Cross-Host Ready）信封设计。

### 1.2 第一性原理与核心协议不变量（Hard Invariants）

`v2.19.0` 将跨 Bot 协作收敛为三条正交原语：**Async Bot Mail（异步点对点信件）** + **Work Items Shared State（共享工作项真相源）** + **Bot Group Rooms（受控多 Bot 协作群）**。全链路强制以下六条代码级不变量（禁止仅靠 Prompt 软约束）：

1. **三类消息严格分离，绝不混用**：
   - `question`：非阻塞异步投递，**唤醒接收方 Bot**；事项所有权保留在发送方。接收方处理后调用 `looper_bot_mail_reply(message_id, body)`，系统**自动回唤发送方 Bot** 继续推进。
   - `handoff`：正式转移事项所有权至接收方 Bot（自动绑定或创建关联 `Work Item`，将 `work_items.manager_id` 切换为接收方或写入 `owns` 链接），唤醒接收方接盘；接收方接盘后**不再无谓回环唤醒发送方**。Worker 层级（`caller_tier == "worker"`）严禁发起 `handoff`（硬拒 `403 FORBIDDEN`）。
   - `status`：**永不唤醒（NEVER WAKES）**。任何进度汇报、阶段播报严禁通过 Bot Mail 发送唤醒信封——一律只写入关联 `Work Item` 的 `work_item_events`（`event_type='commented'` 或状态变更），由协作者按需调用 `looper_bot_work_item_read(work_item_id)` 拉取。代码层若收到 `type='status'` 的邮件发送请求，直接以 `400 INVALID` 拒绝并提示写入 Work Item。
2. **反回声 / 防死循环硬护栏（Anti-Echo & Anti-Loop）**：
   - **纯致谢/确认拦截**：复用 `room.py` 经线上验证的正则策略并抽离为公共纯函数模块 `looper/agents/bot_collab_guards.py`——当 `reply` 或群消息正文命中纯致谢/收尾确认（如 `"收到"`、`"谢谢"`、`"ok"`、`"ack"`、`"lgtm"`、`"已确认"`、`"thanks"` 且无 `?`/`？` 且无可执行请求词）时，**持久化消息但严格抑制唤醒（`wake_suppressed_reason='polite_ack_echo'`）**。
   - **严格跳数上限**：每条邮件线程维护单调递增 `hop_count`，默认 `max_hops = 3`（可通过系统配置 `bot_collab.mail.max_hops` 调整，硬约束范围 `1..10`）。达到上限时拒绝继续自动唤醒，置线程状态为 `circuit_broken`，向关联 `Work Item` 写入 `needs_you` 或告警事件交由操作者裁决。
   - **自发拦截**：`from_bot_id == to_bot_id` 一律 `400 INVALID`（`self_mail_forbidden`）。
   - **幂等去重**：`idempotency_key`（按 `(from_bot_id, idempotency_key)` 建局部唯一索引）命中重复提交时直接返回已有消息记录，绝不重复入队或二次唤醒。
   - **单调能力交集**：所有跨 Bot 协作强制调用 `employee_collab.intersect_employee_capabilities(from_caps, to_caps)` 记录 `effective_capabilities_json`，绝不允许借道高权限 Bot 提权。
3. **热重启不丢唤醒（Crash-Safe Outbox）**：
   - 所有唤醒动作先在 PostgreSQL 事务内与消息同事务落盘至 `*_wake_outbox` 表（`status='pending'`），再由内存 Dispatcher 经 `MessageBus.publish` 投递至 `manager_address(target_bot_id)` 并标记 `dispatched`。服务热重启或崩溃恢复时，启动阶段自动扫描 `pending` / 超时未确认 Outbox 行并重放，确保零唤醒丢失。
4. **共享状态唯一真相源（Zero Duplicate Task Concept）**：
   - 严禁为 Bot Mail 或 Bot Room 另建一套独立任务表；所有跨 Bot 共享上下文、进度日志与人工介入均直接关联既有 `work_items`（`work_item_id` 外键 + `work_item_links`）。
5. **跨主机前向就绪（Cross-Host Ready）**：
   - `bot_mail_threads`、`bot_mail_messages`、`bot_group_rooms` 与信封元数据统一预留可空字段 `target_host_id TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL`（对齐 Migration `2920`）。本地执行时为 `NULL`；后续远程执行主机（`--on <host>`）接入时无需破坏性改表。
6. **默认关闭特性开关（Default-Off Fail-Closed）**：
   - `bot_collab.mail.enabled`（默认 `false`）
   - `bot_collab.rooms.enabled`（默认 `false`）
   - 开关关闭时：对应 Agent 工具**不挂载**至 `OpsScope`，所有 `/api/v1/bot_mail/*` 与 `/api/v1/bot_rooms/*` 端点严格 fail-closed 返回 `403`（`error.code = "FORBIDDEN"`, `reason = "feature_disabled"`），对现有部署实现零行为漂移。

### 1.3 非目标（Non-Goals）

- 不在 `v2.19.0` 实现跨公网/多 Looper 实例的联邦邮件协议（本次仅通过 `target_host_id` 预留跨主机字段契约，单控制面内调度）。
- 不替代任务内 `AgentRoom`（`looper/agents/room.py` 继续服务单任务内 `Planner`/`Worker`/`Reviewer` 施工协同）。
- 不引入任何硬编码模型名、厂商名或 LLM 路由逻辑（严格遵守 RFC 0001，路由与防环 100% 为确定性代码）。
- 不在 `v2.19.0` 中自动向外部 IM 群聊转发内部 Bot Mail 正文（外部推送仍受既有 `outbound_review` 与 `ActionLevel` 管控）。

---

## 2. 总体架构与并行开发轨道划分

为支持 3–4 名编码 Worker 同时并行开发且最大化避免合并冲突，整体工程划分为 **4 条核心轨道（Track A / B / C / D）**，其中 Track C 按 RFC 0003 拆分为 **C1 Web / C2 macOS Desktop / C3 iOS** 三个严格文件零重叠的子轨道。

```mermaid
flowchart LR
    subgraph W1["Wave 1: 后端核心（并行开发，A 先合 → B 轻变基后合）"]
        TA["Track A: Async Bot Mail + Directory + Work Items Linkage (Mig 2940)"]
        TB["Track B: Multi-Bot Group Rooms + Bounded Fanout (Mig 2950)"]
    end
    subgraph W2["Wave 2: 跨端与门禁（对齐冻结契约并行推进）"]
        TC1["Track C1: Web Workbench (web/src/**)"]
        TC2["Track C2: macOS Desktop (desktop/**)"]
        TC3["Track C3: iOS LooperKit (mobile/ios/**)"]
        TD["Track D: Zero-LLM Eval CI Gate + Observability"]
    end
    TA --> TB
    TA --> TC1
    TA --> TC2
    TA --> TC3
    TB --> TC1
    TB --> TC2
    TB --> TC3
    TA --> TD
    TB --> TD
```

### 2.1 Migration 编号预留（基于 `origin/main` 最高 `2930`）

| Migration Order | 文件路径 | 归属轨道 | 变更内容 |
| :--- | :--- | :--- | :--- |
| **`2940`** | `looper/db/migrations/bot_mail_and_directory.py` | **Track A** | 创建 `bot_mail_threads`、`bot_mail_messages`、`bot_mail_wake_outbox`；幂等扩展 `work_item_links.target_kind` CHECK 约束加入 `'bot_mail_thread'` 与 `'bot_group_room'`。 |
| **`2950`** | `looper/db/migrations/bot_group_rooms.py` | **Track B** | 创建 `bot_group_rooms`、`bot_group_room_members`、`bot_group_room_messages`、`bot_group_room_wake_outbox`。 |

> **说明**：经审计确认，Looper 近期迁移（`2840`–`2930`）均由 `connection.ensure_schema()` 自动按 `order` 发现并执行，**无需修改 `looper/db/schema.sql`**；`tests/test_bridge_schema_db.py` 会自动校验迁移的 `pending()` / `apply()` 幂等性与 `rollback_ddl`。

### 2.2 共享注册表清单与严格合入顺序

经审计，`looper/agents/v1_domains/__init__.py` 与 `looper/db/migrations/` 均为自动扫描注册（**零冲突**）。仓库中存在 **6 处共享注册表文件**，必须遵循明确的归属与合入顺序：

| 共享文件 | Track A 改动 | Track B 改动 | Track D 改动 | 冲突化解规则 |
| :--- | :--- | :--- | :--- | :--- |
| `looper/agents/ops/service.py` | 新增 `_with_bot_mail_tools` | 新增 `_with_bot_room_tools` | 不碰 | **A 先合入 `main`**，B 仅需 3 行 rebase |
| `looper/agents/ops/levels.py` | 注册 4 个 `looper_bot_*` 工具 level | 注册 3 个 `looper_bot_room_*` 工具 level | 不碰 | A 先合入，B 追加条目 |
| `tests/test_tool_levels.py` | `RFC_TABLE` 追加 4 项 | `RFC_TABLE` 追加 3 项 | 不碰 | A 先合入，B 追加条目 |
| `tests/operation_levels.json` | 追加 `bot_mail.*` 操作 level | 追加 `bot_rooms.*` 操作 level | 不碰 | A 先合入，B 追加条目 |
| `looper/agents/mobile_auth.py` | `_READ_ONLY_DENIED_OPS` 追加写操作 | `_READ_ONLY_DENIED_OPS` 追加写操作 | 不碰 | A 先合入，B 追加条目 |
| `looper/agents/tiers/manager.py` | 处理 `metadata["bot_mail_wake"]` 静默接单 | 处理 `metadata["bot_room_wake"]` 静默接单 | 不碰 | A 先合入，B 追加独立分支 |
| `looper/loopercli.py` | 注册 `bot-mail` 子命令 | 注册 `bot-rooms` 子命令 | 不碰 | A 先合入，B 追加子命令 |
| `looper/db/work_items.py` | `VALID_TARGET_KINDS` 预留 `bot_mail_thread`、`bot_group_room` | **不碰** | 不碰 | **Track A 单一 Owner** |
| `looper/agents/bot_collab_guards.py` | **新建**公共反回声/防环守卫 | **只读复用** | **只读测试** | **Track A 单一 Owner** |
| `looper/db/collaboration_metrics.py`、`looper/agents/intelligence_loop_metrics.py`、`looper/agents/v1_domains/intelligence_loop.py` | 不碰 | 不碰 | **独占修改** | **Track D 单一 Owner** |

---

## 3. Track A — Async Bot Mail 引擎、Bot 名录发现与 Work Items 联动

### 3.1 数据库 Schema（Migration `2940`：`looper/db/migrations/bot_mail_and_directory.py`）

```sql
CREATE TABLE IF NOT EXISTS bot_mail_threads (
    thread_id                   TEXT PRIMARY KEY,
    subject                     TEXT NOT NULL
                                CHECK (char_length(btrim(subject)) BETWEEN 1 AND 200),
    kind                        TEXT NOT NULL
                                CHECK (kind IN ('question', 'handoff')),
    status                      TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open', 'answered', 'accepted', 'closed', 'circuit_broken')),
    initiator_bot_id            TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    current_owner_bot_id        TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    work_item_id                TEXT NULL REFERENCES work_items(item_id) ON DELETE SET NULL,
    target_host_id              TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    hop_count                   INTEGER NOT NULL DEFAULT 1 CHECK (hop_count >= 0),
    max_hops                    INTEGER NOT NULL DEFAULT 3 CHECK (max_hops BETWEEN 1 AND 10),
    effective_capabilities_json JSONB NOT NULL DEFAULT '[]'::jsonb
                                CHECK (jsonb_typeof(effective_capabilities_json) = 'array'),
    circuit_break_reason        TEXT NULL,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at                   TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_mail_threads_owner_status
    ON bot_mail_threads (current_owner_bot_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_mail_threads_work_item
    ON bot_mail_threads (work_item_id, updated_at DESC)
    WHERE work_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS bot_mail_messages (
    message_id              TEXT PRIMARY KEY,
    thread_id               TEXT NOT NULL REFERENCES bot_mail_threads(thread_id) ON DELETE CASCADE,
    parent_message_id       TEXT NULL REFERENCES bot_mail_messages(message_id) ON DELETE SET NULL,
    from_bot_id             TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    to_bot_id               TEXT NOT NULL REFERENCES managers(id) ON DELETE RESTRICT,
    message_kind            TEXT NOT NULL
                            CHECK (message_kind IN ('question', 'handoff', 'reply')),
    caller_tier             TEXT NOT NULL DEFAULT 'manager'
                            CHECK (caller_tier IN ('operator', 'manager', 'planner', 'worker')),
    body                    TEXT NOT NULL
                            CHECK (char_length(btrim(body)) BETWEEN 1 AND 16000),
    hop_no                  INTEGER NOT NULL DEFAULT 1 CHECK (hop_no >= 1),
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    idempotency_key         TEXT NULL
                            CHECK (idempotency_key IS NULL OR char_length(btrim(idempotency_key)) BETWEEN 1 AND 128),
    wakes_target            BOOLEAN NOT NULL DEFAULT true,
    wake_suppressed_reason  TEXT NULL
                            CHECK (wake_suppressed_reason IS NULL OR wake_suppressed_reason IN (
                                'polite_ack_echo', 'hop_limit_reached', 'thread_closed', 'handoff_terminal'
                            )),
    read_at                 TIMESTAMPTZ NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT bot_mail_no_self_send CHECK (from_bot_id <> to_bot_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bot_mail_messages_idempotency
    ON bot_mail_messages (from_bot_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bot_mail_messages_inbox
    ON bot_mail_messages (to_bot_id, read_at NULLS FIRST, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_mail_messages_thread
    ON bot_mail_messages (thread_id, created_at ASC);

CREATE TABLE IF NOT EXISTS bot_mail_wake_outbox (
    outbox_id               BIGSERIAL PRIMARY KEY,
    message_id              TEXT NOT NULL UNIQUE REFERENCES bot_mail_messages(message_id) ON DELETE CASCADE,
    thread_id               TEXT NOT NULL REFERENCES bot_mail_threads(thread_id) ON DELETE CASCADE,
    target_bot_id           TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    status                  TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'dispatched', 'dead_letter')),
    attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error              TEXT NOT NULL DEFAULT '',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at           TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_mail_wake_outbox_pending
    ON bot_mail_wake_outbox (status, created_at ASC)
    WHERE status = 'pending';

-- 幂等扩展 work_item_links.target_kind 以同时支持 Track A & Track B
ALTER TABLE work_item_links DROP CONSTRAINT IF EXISTS work_item_links_target_kind_check;
ALTER TABLE work_item_links ADD CONSTRAINT work_item_links_target_kind_check
    CHECK (target_kind IN (
        'task', 'session', 'worker_dispatch', 'user_gate',
        'ledger', 'pr', 'automation', 'watch', 'change_package', 'url',
        'bot_mail_thread', 'bot_group_room'
    ));
```

- **ID 规范**：`thread_id = "bmt_<12hex>"`、`message_id = "bmm_<12hex>"`。
- **回滚 DDL**：按依赖逆序 `DROP TABLE IF EXISTS bot_mail_wake_outbox, bot_mail_messages, bot_mail_threads;`（不强删 `work_item_links` 枚举值以保持向后兼容）。

### 3.2 Bot 名录发现（Directory Discovery）

- 新增纯读函数 `list_peer_bot_directory(exclude_bot_id: str | None, *, pool=None)`（复用 `db_managers.list_managers()` + `list_archived_manager_ids()`）：
  - 仅返回 `enabled == True` 且**不在归档列表**的 Bot；
  - 每条记录仅暴露紧凑字段：`{id, name, description, routing_hint, scope, aliases}`（单条 ≤ 200 字符，总注入预算 ≤ 2,000 字符）；
  - 当 `bot_collab.mail.enabled == True` 时，自动注入每个活跃 Bot 的回合上下文（`Peer Bots Directory:`），替代人工手写 Bot ID。
- 同步提供工具 `looper_bot_list`（`ActionLevel.INSIDE`，只读），允许 Bot 在回合内按关键词或全量刷新同级 Bot 名录。

### 3.3 Agent 工具契约（动态挂载，静态 `MANAGER_TOOLS` 不变）

仅当 `bot_collab.mail.enabled == True` 时由 `ManagerOps._with_bot_mail_tools` 挂载以下 4 个工具（全部 `ActionLevel.INSIDE`）：

1. **`looper_bot_list(query?: str)`**
   - 返回 `{bots: [{id, name, description, scope, aliases}], total: int}`。
2. **`looper_bot_mail_send(to_bot, type, subject, body, work_item_id?, target_host_id?, idempotency_key?)`**
   - `type`: 仅允许 `"question"` | `"handoff"`；传入 `"status"` 硬拒 `400 INVALID`（`status_never_mailed_use_work_item`）。
   - `to_bot`: 必须为已启用且未归档的 peer Bot，且 `to_bot != caller_bot_id`（否则 `400 INVALID` / `404 NOT_FOUND`）。
   - `handoff` 校验：若 `caller_tier == "worker"` 硬拒 `403 FORBIDDEN`；成功时若传入 `work_item_id`，更新 `work_items.manager_id = to_bot` 并写入 `work_item_links(target_kind='bot_mail_thread', relation='owns')` 与 `work_item_events(event_type='updated', payload={'handoff_from': from_bot, 'handoff_to': to_bot, 'thread_id': thread_id})`；若未传 `work_item_id` 且 `work_items.enabled == True`，自动创建一条 `in_progress` Work Item 归属 `to_bot` 并关联。
   - `question` 校验：所有权保留在 `from_bot`；若传入 `work_item_id`，写入 `work_item_links(target_kind='bot_mail_thread', relation='related')`。
   - 返回 `{thread_id, message_id, status, work_item_id, wakes_target, deduplicated}`。
3. **`looper_bot_mail_reply(message_id, body, idempotency_key?)`**
   - 校验调用方必须是该消息的 `to_bot_id` 或线程参与方；校验线程未处于 `closed` / `circuit_broken`。
   - **反回声检测**：调用 `bot_collab_guards.is_polite_ack_echo(body)`。若命中纯致谢/确认：消息正常落库，`wakes_target=False`，`wake_suppressed_reason='polite_ack_echo'`，不写入 `bot_mail_wake_outbox`。
   - **跳数熔断检测**：若 `thread.hop_count + 1 > thread.max_hops`：消息落库但 `wakes_target=False`，`wake_suppressed_reason='hop_limit_reached'`，线程置为 `circuit_broken`（`circuit_break_reason='hop_limit_reached'`），若关联 `work_item_id` 则写入一条提醒事件。
   - 否则：`thread.hop_count += 1`，`wakes_target=True`，同事务写入 `bot_mail_wake_outbox` 自动回唤原发送方 `parent.from_bot_id`（若原线程为 `question`，置状态为 `answered`；若为 `handoff` 且接收方显式回复确认接盘，置状态为 `accepted` 且仅在包含实质问题时回唤）。
   - 返回 `{thread_id, message_id, hop_no, thread_status, wakes_target, wake_suppressed_reason, deduplicated}`。
4. **`looper_bot_work_item_read(work_item_id)`**
   - 读取共享 `Work Item` 的当前状态、摘要、最近 20 条 `work_item_events`（含各 Bot 写入的 `status` 评论）及 `work_item_links`，让 Bot 无需发邮件即可按需查进度。

### 3.4 异步唤醒分发器（Crash-Safe Wakeup Dispatcher）

- **投递路径**：事务提交后立即触发异步投递器 `BotMailWakeDispatcher.dispatch_pending()`，构造 `MessageEnvelope`:
  - `source = manager_address(from_bot_id)`
  - `target = manager_address(target_bot_id)`
  - `message_type = MessageType.USER_MESSAGE`
  - `correlation_id = f"botmail-{message_id}"`
  - `metadata = {"bot_mail_wake": {"thread_id": ..., "message_id": ..., "kind": ..., "from_bot_id": ..., "work_item_id": ..., "hop_no": ..., "target_host_id": ...}}`
- **静默接单（`looper/agents/tiers/manager.py`）**：识别 `metadata["bot_mail_wake"]` 后，走后台静默回合——不向操作者主聊天窗写入合成 `user` 气泡，回合内自动提示“如需回复发件 Bot 请调用 `looper_bot_mail_reply`；进度更新请写入 Work Item 而非发邮件；纯收到/致谢请勿回复”。
- **热重启恢复**：`looper serve` 启动时调用 `reconcile_pending_wakes()`，重放 `status='pending'` 且 `attempts < 5` 的 Outbox 行；超过 5 次失败置 `dead_letter` 并记录结构化告警日志。

### 3.5 冻结 HTTP API、SSE 与 CLI 契约（Track A）

| Operation ID | Method & Path | 权限 / Risk | 请求体核心字段 | 响应体核心字段 |
| :--- | :--- | :--- | :--- | :--- |
| `bot_mail.settings_get` | `POST /api/v1/bot_mail/settings/get` | read / operator | `{}` | `{enabled, max_hops}` |
| `bot_mail.settings_set` | `POST /api/v1/bot_mail/settings/set` | write / operator | `{enabled?, max_hops?}` | `{enabled, max_hops}` |
| `bot_mail.directory` | `POST /api/v1/bot_mail/directory` | read | `{query?}` | `{bots: [...], total}` |
| `bot_mail.threads_list` | `POST /api/v1/bot_mail/threads/list` | read | `{bot_id?, status?, work_item_id?, limit?, cursor?}` | `{threads: [...], next_cursor}` |
| `bot_mail.thread_get` | `POST /api/v1/bot_mail/threads/get` | read | `{thread_id}` | `{thread, messages: [...]}` |
| `bot_mail.send` | `POST /api/v1/bot_mail/send` | write / operator | `{from_bot_id, to_bot_id, kind, subject, body, work_item_id?, target_host_id?, idempotency_key?}` | `{thread, message, deduplicated}` |
| `bot_mail.reply` | `POST /api/v1/bot_mail/reply` | write / operator | `{message_id, from_bot_id, body, idempotency_key?}` | `{thread, message, deduplicated}` |
| `bot_mail.thread_close` | `POST /api/v1/bot_mail/threads/close` | write / operator | `{thread_id, reason?}` | `{thread}` |

- **只读设备限制（`mobile_auth.py`）**：`bot_mail.settings_set`、`bot_mail.send`、`bot_mail.reply`、`bot_mail.thread_close` 全部加入 `_READ_ONLY_DENIED_OPS`。
- **SSE 事件**：通过 `Broadcaster` 发布 `bot_mail.updated`：
  ```json
  {
    "type": "bot_mail.updated",
    "thread_id": "bmt_...",
    "message_id": "bmm_...",
    "kind": "question",
    "status": "open",
    "from_bot_id": "bot-architect",
    "to_bot_id": "bot-reviewer",
    "work_item_id": "wi_...",
    "wakes_target": true,
    "wake_suppressed_reason": null,
    "updated_at": "2026-12-29T12:00:00Z"
  }
  ```
- **CLI（`loopercli bot-mail`）**：
  - `loopercli bot-mail directory [--query ...]`
  - `loopercli bot-mail list [--bot <id>] [--status <open|answered|accepted|closed|circuit_broken>] [--work-item <id>]`
  - `loopercli bot-mail show <thread_id>`
  - `loopercli bot-mail send --from <bot> --to <bot> --kind <question|handoff> --subject <text> --body <text> [--work-item <id>] [--on <host>]`
  - `loopercli bot-mail reply --message-id <id> --from <bot> --body <text>`
  - `loopercli bot-mail close <thread_id>`

### 3.6 标准化错误码（Track A & Track B 通用）

| HTTP Status | `error.code` | `reason` 示例 | 触发场景 |
| :--- | :--- | :--- | :--- |
| `400` | `INVALID` | `status_never_mailed_use_work_item` / `self_mail_forbidden` / `invalid_body` | 尝试发 `status` 邮件、给自己发信、正文为空或超长 |
| `403` | `FORBIDDEN` | `feature_disabled` / `worker_handoff_forbidden` / `device_read_only` | 默认关闭开关未开、Worker 发起 handoff、只读设备调写接口 |
| `404` | `NOT_FOUND` | `bot_not_found` / `thread_not_found` / `room_not_found` | 目标 Bot 不存在/已停用/已归档，或线程/群不存在 |
| `409` | `CONFLICT` | `thread_closed` / `thread_circuit_broken` / `room_archived` | 向已关闭或已熔断的线程/归档群发消息 |
| `429` | `RATE_LIMITED` | `room_post_rate_limited` / `mail_rate_limited` | 超过每分钟每 Bot 发送速率上限 |

---

## 4. Track B — 多 Bot 协作群（Multi-Bot Group Rooms）

### 4.1 数据库 Schema（Migration `2950`：`looper/db/migrations/bot_group_rooms.py`）

```sql
CREATE TABLE IF NOT EXISTS bot_group_rooms (
    room_id                 TEXT PRIMARY KEY,
    name                    TEXT NOT NULL
                            CHECK (char_length(btrim(name)) BETWEEN 1 AND 120),
    topic                   TEXT NOT NULL DEFAULT '',
    status                  TEXT NOT NULL DEFAULT 'active'
                            CHECK (status IN ('active', 'archived')),
    work_item_id            TEXT NULL REFERENCES work_items(item_id) ON DELETE SET NULL,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    max_wakes_per_message   INTEGER NOT NULL DEFAULT 2 CHECK (max_wakes_per_message BETWEEN 1 AND 4),
    max_auto_rounds         INTEGER NOT NULL DEFAULT 6 CHECK (max_auto_rounds BETWEEN 2 AND 20),
    auto_round_count        INTEGER NOT NULL DEFAULT 0 CHECK (auto_round_count >= 0),
    created_by              TEXT NOT NULL DEFAULT 'operator',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    archived_at             TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_bot_group_rooms_status_updated
    ON bot_group_rooms (status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_group_rooms_work_item
    ON bot_group_rooms (work_item_id)
    WHERE work_item_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS bot_group_room_members (
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    bot_id                  TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    role                    TEXT NOT NULL DEFAULT 'member'
                            CHECK (role IN ('coordinator', 'member', 'observer')),
    muted                   BOOLEAN NOT NULL DEFAULT false,
    joined_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (room_id, bot_id)
);

CREATE TABLE IF NOT EXISTS bot_group_room_messages (
    message_id              TEXT PRIMARY KEY,
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    sender_kind             TEXT NOT NULL CHECK (sender_kind IN ('operator', 'bot', 'system')),
    sender_id               TEXT NOT NULL CHECK (char_length(btrim(sender_id)) BETWEEN 1 AND 128),
    body                    TEXT NOT NULL CHECK (char_length(btrim(body)) BETWEEN 1 AND 16000),
    mentions_json           JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(mentions_json) = 'array'),
    woken_bots_json         JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(woken_bots_json) = 'array'),
    suppressed_bots_json    JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(suppressed_bots_json) = 'array'),
    wake_suppressed_reason  TEXT NULL
                            CHECK (wake_suppressed_reason IS NULL OR wake_suppressed_reason IN (
                                'polite_ack_echo', 'no_explicit_mention', 'fanout_capped',
                                'auto_round_limit', 'observer_or_muted'
                            )),
    reply_to_message_id     TEXT NULL REFERENCES bot_group_room_messages(message_id) ON DELETE SET NULL,
    idempotency_key         TEXT NULL
                            CHECK (idempotency_key IS NULL OR char_length(btrim(idempotency_key)) BETWEEN 1 AND 128),
    round_no                INTEGER NOT NULL DEFAULT 1 CHECK (round_no >= 1),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bot_group_room_messages_idempotency
    ON bot_group_room_messages (room_id, sender_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bot_group_room_messages_room_time
    ON bot_group_room_messages (room_id, created_at ASC);

CREATE TABLE IF NOT EXISTS bot_group_room_wake_outbox (
    outbox_id               BIGSERIAL PRIMARY KEY,
    message_id              TEXT NOT NULL REFERENCES bot_group_room_messages(message_id) ON DELETE CASCADE,
    room_id                 TEXT NOT NULL REFERENCES bot_group_rooms(room_id) ON DELETE CASCADE,
    target_bot_id           TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    target_host_id          TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    status                  TEXT NOT NULL DEFAULT 'pending'
                            CHECK (status IN ('pending', 'dispatched', 'dead_letter')),
    attempts                INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error              TEXT NOT NULL DEFAULT '',
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    dispatched_at           TIMESTAMPTZ NULL,
    UNIQUE (message_id, target_bot_id)
);

CREATE INDEX IF NOT EXISTS idx_bot_group_room_wake_outbox_pending
    ON bot_group_room_wake_outbox (status, created_at ASC)
    WHERE status = 'pending';
```

- **ID 规范**：`room_id = "bgr_<12hex>"`、`message_id = "bgrm_<12hex>"`。

### 4.2 群路由、有界扇出与反回声收敛规则

1. **显式 `@mention` 驱动，禁止隐式全员广播风暴**：
   - 复用 `room.extract_mentions(body)` 提取 `@bot-architect`、`@bot-reviewer` 等提及（自动忽略代码块、行内代码与邮箱地址），支持按 `bot_id`、Bot `name` 或 `routing_aliases` 解析为群成员。
   - **未提及任何成员**：`sender_kind == 'bot'` 时严格不唤醒任何人（`wake_suppressed_reason='no_explicit_mention'`）；`sender_kind == 'operator'` 且未 `@` 任何人时，仅唤醒群内 `role == 'coordinator'` 的 1 名 Bot（无 coordinator 则不唤醒，防止群聊广播雪崩）。
   - **永不自唤、不唤静音/观察者**：自动剔除 `sender_id`、`muted == True`、`role == 'observer'` 及已停用/已归档的 Bot。
2. **有界每轮扇出（Bounded Fanout：`max_wakes_per_message = 2`）**：
   - 单条消息最多唤醒 `room.max_wakes_per_message`（默认 `2`，上限 `4`）名 Bot，按正文 `@mention` 出现顺序截取；被截断的候选 Bot 记录在 `suppressed_bots_json` 中并在工具回执中显式告知发送方。
3. **反回声与多轮收敛助推（Anti-Echo & Convergence Nudge）**：
   - **纯致谢拦截**：`sender_kind == 'bot'` 且 `bot_collab_guards.is_polite_ack_echo(body)` 为真时，即使正文包含 `@bot-xxx` 也**绝不唤醒**（`wake_suppressed_reason='polite_ack_echo'`）。
   - **连续自动轮次计数与收敛**：操作者发消息时 `auto_round_count` 归零；每次 Bot 唤醒其他 Bot 时 `auto_round_count += 1`：
     - 当 `auto_round_count == max_auto_rounds - 1` 时，向被唤醒 Bot 注入收敛提示（`[CONVERGENCE NUDGE]`：请在本轮给出结论或明确升级给操作者，勿继续互相追问）。
     - 当 `auto_round_count >= max_auto_rounds` 时，硬阻断继续自动唤醒（`wake_suppressed_reason='auto_round_limit'`），追加一条 `sender_kind='system'` 的收敛摘要消息提示操作者介入。
4. **Work Item 联动**：创建或更新 Room 时传入 `work_item_id` 将自动写入 `work_item_links(target_kind='bot_group_room', relation='related')`；群内成员可随时调用 `looper_bot_work_item_read` 读写共享上下文。

### 4.3 Agent 工具契约（动态挂载，仅 `bot_collab.rooms.enabled == True` 时暴露）

由 `ManagerOps._with_bot_room_tools` 动态挂载（全部 `ActionLevel.INSIDE`）：
1. **`looper_bot_room_post(room_id, body, reply_to_message_id?, idempotency_key?)`**
   - 校验调用方为该群非 `observer` 成员且群处于 `active`。
   - 返回 `{message_id, room_id, woken_bots, suppressed_bots, wake_suppressed_reason, auto_round_count, deduplicated}`。
2. **`looper_bot_room_read(room_id, after_message_id?, limit?)`**（`limit` 默认 `20`，上限 `50`）
   - 返回 `{room, members, messages}`。
3. **`looper_bot_room_members(room_id)`**
   - 返回 `{room_id, members: [{bot_id, name, role, muted, enabled}]}`。

### 4.4 冻结 HTTP API、SSE 与 CLI 契约（Track B）

| Operation ID | Method & Path | 权限 / Risk | 请求体核心字段 | 响应体核心字段 |
| :--- | :--- | :--- | :--- | :--- |
| `bot_rooms.settings_get` | `POST /api/v1/bot_rooms/settings/get` | read / operator | `{}` | `{enabled, default_max_wakes_per_message, default_max_auto_rounds}` |
| `bot_rooms.settings_set` | `POST /api/v1/bot_rooms/settings/set` | write / operator | `{enabled?, default_max_wakes_per_message?, default_max_auto_rounds?}` | `{enabled, default_max_wakes_per_message, default_max_auto_rounds}` |
| `bot_rooms.list` | `POST /api/v1/bot_rooms/list` | read | `{status?, bot_id?, work_item_id?, limit?}` | `{rooms: [...]}` |
| `bot_rooms.create` | `POST /api/v1/bot_rooms/create` | write / operator | `{name, topic?, member_bot_ids, coordinator_bot_id?, work_item_id?, target_host_id?, max_wakes_per_message?, max_auto_rounds?}` | `{room, members}` |
| `bot_rooms.get` | `POST /api/v1/bot_rooms/get` | read | `{room_id, limit?}` | `{room, members, messages}` |
| `bot_rooms.members_update` | `POST /api/v1/bot_rooms/members/update` | write / operator | `{room_id, add_bot_ids?, remove_bot_ids?, roles?, muted?}` | `{room_id, members}` |
| `bot_rooms.post` | `POST /api/v1/bot_rooms/post` | write / operator | `{room_id, body, reply_to_message_id?, idempotency_key?}` | `{message, woken_bots, suppressed_bots}` |
| `bot_rooms.archive` | `POST /api/v1/bot_rooms/archive` | write / operator | `{room_id}` | `{room}` |

- **只读设备限制（`mobile_auth.py`）**：`bot_rooms.settings_set`、`bot_rooms.create`、`bot_rooms.members_update`、`bot_rooms.post`、`bot_rooms.archive` 全部加入 `_READ_ONLY_DENIED_OPS`。
- **SSE 事件**：通过 `Broadcaster` 发布 `bot_room.message`：
  ```json
  {
    "type": "bot_room.message",
    "room_id": "bgr_...",
    "message_id": "bgrm_...",
    "sender_kind": "bot",
    "sender_id": "bot-architect",
    "mentions": ["bot-reviewer"],
    "woken_bots": ["bot-reviewer"],
    "suppressed_bots": [],
    "wake_suppressed_reason": null,
    "auto_round_count": 1,
    "created_at": "2026-12-29T12:01:00Z"
  }
  ```
- **CLI（`loopercli bot-rooms`）**：
  - `loopercli bot-rooms list [--status active|archived] [--work-item <id>]`
  - `loopercli bot-rooms create --name <name> --members <bot1,bot2> [--coordinator <bot>] [--work-item <id>]`
  - `loopercli bot-rooms show <room_id> [--limit 30]`
  - `loopercli bot-rooms post <room_id> --body <text>`
  - `loopercli bot-rooms archive <room_id>`

---

## 5. Track C — Web、macOS Desktop 与 iOS（RFC 0003）跨端适配

Track C 严格拆分为三个**零文件重叠**的子轨道，全部消费上述冻结的 `/api/v1/bot_mail/*`、`/api/v1/bot_rooms/*` 与 SSE 事件，并对旧版 Looper 服务端（返回 `404` 或 `403 feature_disabled`）优雅降级隐藏入口。

### 5.1 Track C1 — Web Workbench（`web/src/**`）

- **Browser Stand-in 守卫（重要）**：严禁在全局壳层或应用启动路径无条件发出 `/api/v1/bot_mail/*` 或 `/api/v1/bot_rooms/*` 请求，必须按需懒加载（点击抽屉/标签或检查已有设置开关后才请求），确保 `tests/test_gate_pagination_browser.py` 100% 通过。
- **核心组件与视图**：
  1. `web/src/lib/bot-collab-api.ts`：强类型 API 客户端 + `bot_mail.updated` / `bot_room.message` SSE 订阅适配器。
  2. `web/src/components/bot-mail-drawer.tsx`：Bot Mail 收件箱与线程追踪抽屉——展示 `question` / `handoff` 徽章、跳数 `hop_count / max_hops`、熔断状态提示（`circuit_broken` 可一键关闭或人工接管）及关联 `Work Item` 直达链接。
  3. `web/src/components/bot-group-room-panel.tsx`：多 Bot 协作群面板——顶部紧凑成员条（显示 `coordinator` / `member` / `muted` 状态）、输入框 `@Bot` 自动补全（复用 `composer-autocomplete.tsx` 模式，按群成员过滤）、消息气泡展示实际唤醒的 Bot 列表与被抑制原因徽章（如 `已抑制回声` / `扇出上限 2`）。
  4. `web/src/components/work-items-drawer.tsx`（最小增量）：在 Work Item 时间线中渲染关联 `bot_mail_thread` 的交接/问答徽章，点击直接打开对应 Bot Mail 线程抽屉。
- **验收门禁**：`cd web && npx tsc -b && npm test && npm run build`；满足 `AGENTS.md` 独立 UX 评估器门禁（`zh`/`en` 双语、light/dark 语义化 Token 零裸色板、低频详情默认折叠）。

### 5.2 Track C2 — macOS Desktop（`desktop/**`）

- **拥有范围**：`desktop/src/**` 及对应 Vitest 单测。
- **核心适配**：
  1. `desktop/src/main/sse-client.ts`：注册 `bot_mail.updated` 与 `bot_room.message` 事件透传，支持对旧版服务端零报错忽略。
  2. `desktop/src/main/ipc-bot-collab.ts` + `desktop/src/preload/preload-shell.ts`：暴露只读摘要与快速发帖/回复 IPC（`botCollab:summary`、`botCollab:postRoom`、`botCollab:replyMail`），自动处理 `403 feature_disabled` 与 `404` 降级。
  3. `desktop/src/shell/fleet-popover.html` & `desktop/src/shell/quick-ask.html`：
     - Fleet Popover 展示待处理跨 Bot 邮件未读/熔断徽章（默认仅在有未处理线程时显示，零视觉噪音）；
     - Quick Ask 支持选择已有 Bot Group Room 并使用 `@Bot` 快捷触发。
- **验收门禁**（RFC 0003 §6.1）：`cd desktop && npm run typecheck && npm test && npm run build`。

### 5.3 Track C3 — iOS `LooperKit` & `LooperApp`（`mobile/ios/**`，RFC 0003）

- **拥有范围**：`mobile/ios/**`（禁止修改 `looper/`）。
- **核心适配**：
  1. `mobile/ios/LooperKit/Sources/LooperKit/Models/BotCollabModels.swift`：Swift 6 `Sendable` + `Codable` 模型（`BotMailThread`、`BotMailMessage`、`BotGroupRoom`、`BotGroupRoomMember`、`BotGroupRoomMessage`），所有新增可选字段提供向后兼容默认值解码。
  2. `mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift` + `SSEStreamClient.swift`：新增 `listBotMailThreads`、`getBotMailThread`、`listBotRooms`、`getBotRoom`、`postBotRoomMessage`（读优先；`read_only` 设备自动隐藏写操作按钮）及 `bot_mail.updated` / `bot_room.message` SSE 解码。
  3. `mobile/ios/LooperApp/`：在 Work Item 详情页与活动时间线展示跨 Bot 邮件与群聊只读时间线，遇到 `circuit_broken` 线程展示可操作审批/接管入口。
- **验收门禁**（RFC 0003 §6.2）：`cd mobile/ios/LooperKit && swift build && swift test`；新增 Swift 文件时同步运行 `xcodegen generate` 并验证 iOS 构建。

---

## 6. Track D — 零 LLM Eval CI 门禁与可观测性集成

### 6.1 零 LLM 回归门禁（`evals/prompt_regression/flywheel_cases/` + `flywheel_contract_runner.py`）

新增 **5 条 100% 公开安全、SHA256 签名、零数据库/零网络/零 LLM** 的确定性回归用例，在每次 CI 运行时直接执行真实的 `bot_mail` / `bot_rooms` / `bot_collab_guards` 守卫代码（双向断言：负例拦死 + 正例放行）：

| Case ID（`flywheel_cases/<id>.json`） | `contract_target` | 核心验证不变量（负例 + 正例对照） |
| :--- | :--- | :--- |
| `bot-mail-question-async-wake-reply` | `bot_mail_question_async_wake_reply` | `question` 保留发送方所有权并唤醒接收方；接收方 `reply` 自动回唤发送方；`deduplicated` 幂等键防重复唤醒。 |
| `bot-mail-handoff-ownership-transfer` | `bot_mail_handoff_ownership_transfer` | `handoff` 转移 Work Item 所有权至接收方且不无谓回环；`caller_tier="worker"` 发起 `handoff` 硬拒 `403 FORBIDDEN`；能力交集单调不提权。 |
| `bot-mail-status-never-wakes` | `bot_mail_status_never_wakes` | 尝试以 `type="status"` 发送邮件硬拒 `400 INVALID`（`status_never_mailed_use_work_item`）；进度写入 Work Item 事件产生零唤醒 Outbox 行。 |
| `bot-mail-anti-echo-hop-cap` | `bot_mail_anti_echo_hop_cap` | 纯致谢回复（`"收到，谢谢"` / `"ack, lgtm"`）落库但 `wakes_target=False`（`polite_ack_echo`）；超过 `max_hops=3` 触发 `circuit_broken`；自发信硬拒 `self_mail_forbidden`。 |
| `bot-room-bounded-fanout-anti-echo` | `bot_room_bounded_fanout_anti_echo` | 单条群消息 `@` 4 个 Bot 时仅唤醒前 `max_wakes_per_message=2` 个并记录 `suppressed_bots`；无 `@mention` 的 Bot 发言不触发全员唤醒；纯致谢不唤醒；达 `max_auto_rounds` 硬阻断并输出收敛提示。 |

### 6.2 可观测性集成（`intelligence_loop` & `collaboration_overview`）

在既有零 LLM 聚合接口中增加 `bot_collab` 子对象（向后兼容增量字段，无表或功能关闭时优雅返回零值）：

1. **`looper/db/collaboration_metrics.py`（`collaboration_overview`）与 `looper/agents/intelligence_loop_metrics.py`**：
   - `mail_sent_total`（按 `question` / `handoff` / `reply` 分桶）
   - `mail_median_reply_latency_ms`（`question` → 首次 `reply` 中位延迟，无样本返回 `null` 绝不伪造 `0`）
   - `handoff_completion_rate`（`accepted` / 总 `handoff`，含 `sample_size` 与 `low_sample` 护栏）
   - `anti_echo_suppressed_total` & `circuit_broken_threads_total`（回声拦截与跳数熔断次数）
   - `room_messages_total`、`room_wakes_dispatched_total`、`room_wakes_suppressed_total`（按原因分桶：`polite_ack_echo` / `fanout_capped` / `auto_round_limit` / `no_explicit_mention`）
   - `outbox_dead_letter_total`（唤醒死信计数，用于健康巡检告警）
2. **`looper/agents/v1_domains/intelligence_loop.py`**：在 `INTELLIGENCE_LOOP_RES` 中以可选增量字段 `bot_collab` 暴露上述指标。

---

## 7. 并行开发文件边界总表（供 Coordinator 直接派发 Worker）

> 规则：各轨道严禁修改“独占新文件/修改文件”列之外的代码；若发现契约缺口，回报 Coordinator 统一协调，严禁私改他轨文件。

| 轨道 | 独占新建文件 | 独占修改文件 | 共享注册表（按 A → B 顺序合入） |
| :--- | :--- | :--- | :--- |
| **Track A**<br>Async Bot Mail + Directory + Work Items | `looper/db/migrations/bot_mail_and_directory.py` (`2940`)<br>`looper/db/bot_mail.py`<br>`looper/agents/bot_collab_guards.py`<br>`looper/agents/bot_mail.py`<br>`looper/agents/ops/bot_mail.py`<br>`looper/agents/v1_domains/bot_mail.py`<br>`tests/test_bot_mail_db.py`<br>`tests/test_bot_mail_protocol.py` | `looper/db/work_items.py`（仅 `VALID_TARGET_KINDS` 预留 `bot_mail_thread` / `bot_group_room`）<br>`looper/agents/v1_domains/work_items.py`（同步枚举） | `looper/agents/ops/service.py`<br>`looper/agents/ops/levels.py`<br>`looper/agents/tiers/manager.py`<br>`looper/agents/mobile_auth.py`<br>`looper/loopercli.py`<br>`tests/operation_levels.json`<br>`tests/test_tool_levels.py` |
| **Track B**<br>Multi-Bot Group Rooms | `looper/db/migrations/bot_group_rooms.py` (`2950`)<br>`looper/db/bot_rooms.py`<br>`looper/agents/bot_rooms.py`<br>`looper/agents/ops/bot_rooms.py`<br>`looper/agents/v1_domains/bot_rooms.py`<br>`tests/test_bot_rooms_db.py`<br>`tests/test_bot_rooms_routing.py` | （无独占既有文件修改，只读复用 `bot_collab_guards.py`） | A 合入后轻变基追加至上述同 7 个共享注册表文件 |
| **Track C1**<br>Web Workbench | `web/src/lib/bot-collab-api.ts`<br>`web/src/components/bot-mail-drawer.tsx`<br>`web/src/components/bot-mail-drawer.test.tsx`<br>`web/src/components/bot-group-room-panel.tsx`<br>`web/src/components/bot-group-room-panel.test.tsx` | `web/src/components/work-items-drawer.tsx`（最小徽章增量）<br>`web/src/pages/work.tsx`（懒加载入口） | 无（严格 0 后端文件改动） |
| **Track C2**<br>macOS Desktop | `desktop/src/main/ipc-bot-collab.ts`<br>`desktop/src/main/ipc-bot-collab.test.ts` | `desktop/src/main/sse-client.ts`<br>`desktop/src/main/main.ts`<br>`desktop/src/preload/preload-shell.ts`<br>`desktop/src/shell/fleet-popover.html`<br>`desktop/src/shell/quick-ask.html` | 无（严格 `desktop/**`） |
| **Track C3**<br>iOS (RFC 0003) | `mobile/ios/LooperKit/Sources/LooperKit/Models/BotCollabModels.swift`<br>`mobile/ios/LooperKit/Tests/LooperKitTests/BotCollabModelsTests.swift` | `mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift`<br>`mobile/ios/LooperKit/Sources/LooperKit/Transport/SSEStreamClient.swift`<br>`mobile/ios/LooperApp/` 相关只读时间线视图 | 无（严格 `mobile/ios/**`） |
| **Track D**<br>Zero-LLM Eval & Observability | `evals/prompt_regression/flywheel_cases/bot-mail-question-async-wake-reply.json`<br>`evals/prompt_regression/flywheel_cases/bot-mail-handoff-ownership-transfer.json`<br>`evals/prompt_regression/flywheel_cases/bot-mail-status-never-wakes.json`<br>`evals/prompt_regression/flywheel_cases/bot-mail-anti-echo-hop-cap.json`<br>`evals/prompt_regression/flywheel_cases/bot-room-bounded-fanout-anti-echo.json`<br>`tests/test_bot_collab_observability_db.py` | `evals/prompt_regression/flywheel_contract_runner.py`<br>`looper/db/collaboration_metrics.py`<br>`looper/agents/intelligence_loop_metrics.py`<br>`looper/agents/v1_domains/intelligence_loop.py` | 无（在 Track A + B 合入后执行） |

---

## 8. 验证、灰度发布与回滚方案

### 8.1 分层验证矩阵

1. **一次性 PostgreSQL 数据库测试**（`LOOPER_TEST_DATABASE_URL`）：
   - `tests/test_bridge_schema_db.py`：验证 Migration `2940`、`2950` 在空白库与历史桥接库上的幂等升级与表结构一致性。
   - `tests/test_bot_mail_db.py` & `tests/test_bot_rooms_db.py`：覆盖外键、CHECK 约束、幂等键冲突去重、热重启 Outbox 重放、Work Items 联动。
2. **协议与安全契约测试**：
   - `tests/test_tool_levels.py`：校验全部 7 个新工具与全部 `/api/v1/bot_mail/*`、`/api/v1/bot_rooms/*` 操作的 `ActionLevel` 与 `mobile_auth.py` 只读设备拦截。
   - `tests/test_bot_mail_protocol.py` & `tests/test_bot_rooms_routing.py`：验证默认关闭 fail-closed、纯致谢反回声、`status` 永不唤醒、`hop_count` 熔断、Worker `handoff` 403、单调能力交集、群有界扇出（`max_wakes_per_message=2`）与自动轮次收敛。
3. **零 LLM Eval CI 门禁**：
   - 运行 `evals/prompt_regression/flywheel_contract_runner.py` 对应测试套件，确认 5 条新用例 SHA256 校验与正负例断言 100% 绿灯。
4. **跨端与真实路径冒烟**：
   - Web：`tests/test_gate_pagination_browser.py` + Vitest + 无头浏览器截图检查 + 独立 UX 评估器 `PASS`。
   - Desktop：`cd desktop && npm run typecheck && npm test && npm run build`。
   - iOS：`cd mobile/ios/LooperKit && swift build && swift test`。
   - 隔离端口 `looper serve`（非 8767 + 临时 `--runtime-root` + 临时 PG 库）端到端实测两个测试 Bot（`bot-architect` 与 `bot-reviewer`）完成一次 `question → reply` 异步往返与一次多 Bot 群 `@mention` 扇出验证。

### 8.2 安全灰度与一键回滚

- **Phase 0（合入默认关闭）**：Track A/B/C/D 依次合入 `main` 并随 `v2.19.0` 发布；`bot_collab.mail.enabled` 与 `bot_collab.rooms.enabled` 默认均为 `false`，老用户零感知、零额外 Token 开销。
- **Phase 1（单实例开启 Bot Mail）**：操作者在设置或 CLI 开启 `bot_collab.mail.enabled = true`，观察 `intelligence_loop.bot_collab` 下的 `anti_echo_suppressed_total`、`circuit_broken_threads_total` 与 `outbox_dead_letter_total`（期望死信为 `0`）。
- **Phase 2（开启 Bot Group Rooms）**：确认 Bot Mail 稳定后开启 `bot_collab.rooms.enabled = true`，默认维持 `max_wakes_per_message = 2`、`max_auto_rounds = 6`。
- **即时止损与回滚**：
  - **秒级止损**：将 `bot_collab.mail.enabled` / `bot_collab.rooms.enabled` 置回 `false`，立即停止工具暴露、接口写入与 Outbox 投递，既有历史数据与 Work Items 完整保留无损。
  - **完全代码回滚**：按逆序 revert Track D → C → B → A；数据库表为纯增量表，保留不影响旧版服务启动，亦可按需在停服维护窗口执行 `2950` / `2940` 的 `rollback_ddl`。
