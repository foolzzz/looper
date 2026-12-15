# RFC：数字员工自主运维架构（Digital Employee Autonomy Layer，v1）

- **状态：** 设计定稿（Wave 2 架构蓝图，分阶段落地：`DE-1` 主动治理 → `DE-2` 数字员工核心实体 → `DE-3` 统一事件总线与实体守望状态机 → `DE-4` 信任分级与自学习飞轮）
- **适用范围：** `looper/db/migrations/`、`looper/agents/`（Managers、Global Routing、Webhooks、Schedules、Event Triage、Intent Rules、Attention、Memory、Model Uses）、`looper/agents/v1_domains/`、`web/` 工作台与设置页、`loopercli`
- **相关文档：**
  - [总体架构文档](../agent-system.md)
  - [全局消息路由层与数字员工模型（PRD & ERD，v0）](global-message-routing-v0.zh-CN.md)
  - [场景管家 RFC](scenario-managers.zh-CN.md)
  - [群聊能力范围 RFC](chat-scopes-v0.zh-CN.md)
  - [事件分流 RFC（v0）](event-triage-v0.zh-CN.md)
  - [主动送达层 RFC（v0）](proactive-delivery-v0.zh-CN.md)
  - [Phase E2：事件驱动 Webhook Gateway 与全局待办胶囊](phase-e2-webhooks-and-attention-v0.zh-CN.md)
  - [Worker 无进展循环熔断与可靠有界外发告警重试队列](no-progress-guard-and-reliable-alerts-v0.zh-CN.md)
  - [记忆层级 RFC](memory-tiers-v0.zh-CN.md) 与 [记忆写入路径 RFC](memory-write-path-v0.zh-CN.md)
  - [RFC 0001：模型使用点必须可配置](../../../rfc/0001-model-uses-are-configurable.md)

---

## 1. 背景、定位与总体原则

在 `v2.15.84` 基线上，Looper 已经落成了数字员工的多项独立零件：场景管家（`managers`）、全局消息路由 Phase 1/2（`routing_rules` + R0–R4）、Webhook Gateway（`webhooks` / `webhook_deliveries`）、定时调度（`schedules`）、事件分流（`triage_events`）与意图规则（`intent_rules`）以及主动送达层（`proactive_deliveries`）。但把这些零件真正整合成**可长期无人值守、可控可审计、越用越稳的“数字员工（Digital Employee）”**时，仍存在六大结构性缺口：

1. **数字员工缺少结构化岗位资产**：当前 `managers` 只有一段平铺的 `system_prompt`，SOP/运维手册无法按需检索加载，名下的定时任务与 Webhook 分散在各自设置页里，缺乏统一的“数字员工实体视图”与开箱即用的安全起步模板。
2. **主动治理体验存在断层**：后端已具备 `intent_rules` 与 `triage_settings`，但缺少完整可视的 UI/CLI 治理闭环、一键低噪声启用的主动值守预设（静默时段/每日上限/晨报）、陈旧待办批量清理，以及跨全部数字员工的统一工作账本（Work Ledger）。
3. **事件入口仍割裂且缺少原生双向连接器**：聊天消息、Webhook 投递、定时巡检与 GitHub 事件仍走各自局部入口，尚未汇入 Global Routing Phase 3 的统一 `InboundEvent` 总线；各层级派发之间缺少代码强制的**单调不增安全画像继承**。
4. **缺少引擎级持久化实体守望（Entity Watch）与漂移防护**：追踪一条 PR、Issue 或线上故障全生命周期时，若仅靠模型对话记忆，极易出现重复骚扰、无限重试、与人工介入“打架”，或操作者迟滞批准过期动作造成误操作。
5. **缺少显式信任阶梯与自动降级保护**：所有数字员工的自主权边界过于二元（全靠人工或全放行），缺少分 Stakes 的 L0–L3 自主等级与异常自动降级熔断。
6. **记忆自整理与权威知识保护未分层闭环**：工作便签长期累积会变脏、变大，但直接让模型静默修改权威知识库或生效中的 Playbook 存在严重幻觉污染风险。

### 设计硬原则（贯穿六大支柱）

- **默认保守、渐进放权**：全部新建能力默认关闭或默认处于最严等级（L0/L1、`operator_only`、只读基线），升级放权必须由操作者显式批准，降级止损由代码自动执行。
- **状态机在引擎，不在 Prompt**：实体守望状态转移、3-strike 熔断、人工接管自动暂停、指纹漂移校验（`409 fingerprint_drifted`）与单调安全交集全部由 Python/PostgreSQL 确定性代码强制执行，模型不可绕过。
- **单调权限与不可信围栏**：所有外部事件内容一律经不可信内容围栏封装；任何子派发或 Playbook 执行的权限只能收紧（交集），永不提权。
- **严格遵守 RFC 0001**：任何新增或复用的模型调用点必须注册在 `looper.agents.model_uses.REGISTRY`，声明静态 `Requirement`，零硬编码模型名，支持 `model_uses.set` 与内置/自定义模式统一切换。

---

## 2. 六大支柱总体架构

```mermaid
flowchart TB
    subgraph P3["Pillar 3: Unified InboundEvent Bus & Bidirectional Connectors"]
        SRC1["Native Chat (Lark / Telegram / Web)"]
        SRC2["Webhooks & Schedules"]
        SRC3["GitHub Issues/PR Connector (Inbound & Outbound)"]
        BUS["Unified InboundEvent Bus\n(Untrusted Fence + Dedupe + Monotonic Security Profile)"]
        SRC1 --> BUS
        SRC2 --> BUS
        SRC3 --> BUS
    end

    subgraph ROUTER["Global Router (R0 Hard Pruning -> R1..R4)"]
        R["R0 Security Pruning -> R1 Explicit -> R2 Rules -> R3 Affinity -> R4 LLM"]
    end

    subgraph P1["Pillar 1: Digital Employee Entity"]
        ENT["Manager Entity\n(SOUL + On-Demand manager_playbooks\n+ Owned Schedules/Webhooks + Safe Investigator Template)"]
    end

    subgraph P4["Pillar 4: Durable EntityWatch State Machine"]
        WATCH["entity_watches\n(watching -> triaging -> waiting_gate -> acting\n-> human_takeover_paused / circuit_broken -> resolved)"]
        GATE["Fingerprint-Guarded Action Gate\n(409 fingerprint_drifted Fail-Closed)"]
        WATCH --- GATE
    end

    subgraph P5["Pillar 5: L0-L3 Trust & Autonomy Graduation"]
        TRUST["L0 Observe / L1 Draft&Gate / L2 Scoped Auto / L3 Bounded Owner\n× 4-Level Stakes (low/medium/high/critical)\n+ Auto-Demotion Circuit Breaker"]
    end

    subgraph P2["Pillar 2: Proactive Governance (DE-1)"]
        GOV["intent_rules & triage_settings UI/CLI\n1-Click Proactive Preset (Quiet/Cap/Brief)\nStale Attention Bulk-Ack + All-Employee Work Ledger"]
    end

    subgraph P6["Pillar 6: Layered Memory & Self-Learning Flywheel"]
        MEM1["Working Scratchpad (PG)\nNightly Bounded Tidy-up + Undo"]
        MEM2["Operational Playbooks & Authoritative Vault\nDiff Proposal -> Human Approval Gate"]
        MEM1 -. "Structured Diff Proposals Only" .-> MEM2
    end

    BUS --> R
    R --> ENT
    ENT --> WATCH
    TRUST -- "Policy Verdict (allow / gate / deny)" --> WATCH
    GATE -- "Approved Outbound Write" --> SRC3
    WATCH --> GOV
    ENT --> MEM1
    MEM2 -- "On-Demand Approved Playbooks" --> ENT
```

---

## 3. 支柱一：数字员工一等实体（Digital Employee Entity）

### 3.1 `SOUL` 结构化身份契约

将 `managers` 表中单一的自由文本 `system_prompt` 升级为结构化分层模型（保持旧 `system_prompt` 100% 向后兼容）：

- **新增列（`managers` 表扩展）**：
  - `soul_spec JSONB NOT NULL DEFAULT '{}'::jsonb`：结构化身份与职责契约，固定 closed schema：
    ```json
    {
      "mission": "一句话岗位使命（<= 200 字）",
      "responsibilities": ["职责条目 1", "职责条目 2"],
      "tone": "简洁、结论先行、带证据链接",
      "non_goals": ["绝不直接合入 PR", "绝不修改生产配置"],
      "escalation_rules": ["遇到未知错误连续 2 次立即升级给操作者"]
    }
    ```
  - `role_template_key TEXT NULL`：创建所依据的内置或自定义模板键（如 `safe_readonly_investigator`）。
  - `autonomy_level TEXT NOT NULL DEFAULT 'L1' CHECK (autonomy_level IN ('L0', 'L1', 'L2', 'L3'))`（对接支柱五）。
- **提示词组装不变量**：`SOUL` 与 `system_prompt` 永远注入在平台硬边界 `agent_settings.Boundaries` 与不可信围栏契约**之前**，绝不覆盖平台工具权限或审批门禁。

### 3.2 结构化按需加载手册：`manager_playbooks`

当数字员工积累 20+ 条 SOP 时，全部塞入常驻 System Prompt 会造成严重的上下文膨胀与注意力稀释。引入结构化按需加载表 `manager_playbooks`：

```sql
CREATE TABLE IF NOT EXISTS manager_playbooks (
    playbook_id         TEXT PRIMARY KEY,          -- 'pb-' + 12 hex
    manager_id          TEXT NOT NULL REFERENCES managers(id) ON DELETE CASCADE,
    slug                TEXT NOT NULL,             -- ^[a-z0-9][a-z0-9_-]{0,63}$
    title               TEXT NOT NULL,
    summary             TEXT NOT NULL DEFAULT '',  -- 一行索引摘要（<= 200 字）供检索
    trigger_tags        TEXT[] NOT NULL DEFAULT '{}'::text[],
    event_kinds         TEXT[] NOT NULL DEFAULT '{}'::text[],
    max_stakes          TEXT NOT NULL DEFAULT 'low'
                        CHECK (max_stakes IN ('low', 'medium', 'high', 'critical')),
    scope_cap_id        TEXT NULL REFERENCES capability_sets(id), -- 单调收紧上限
    steps_md            TEXT NOT NULL,             -- 结构化 Markdown 执行步骤（<= 16 KiB）
    version             INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('draft', 'active', 'archived')),
    approved_by         TEXT NOT NULL DEFAULT 'operator',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (manager_id, slug, version)
);
CREATE INDEX IF NOT EXISTS idx_manager_playbooks_active
    ON manager_playbooks (manager_id, status, slug);
```

- **两阶段按需加载**：
  1. 常驻上下文仅注入该员工 `active` Playbook 的轻量目录索引（`slug` + `title` + `trigger_tags` + 1 行 `summary`，单员工上限 30 条，总计 `< 1.5 KiB`）；
  2. 命中 `InboundEvent` 标签/事件类型，或数字员工调用只读平台工具 `looper_playbook_read(slug)` 时，按需把对应 `steps_md` 注入当前回合，并同时将其声明的 `scope_cap_id` 与 `max_stakes` 叠加到当前回合的安全交集中。

### 3.3 归属调度与 Webhook 统一资产视图

- **归属联动**：
  - `schedules` 与 `webhooks`（`target_manager_id`）在数字员工详情页（`Managers → <员工> → 自动化资产`）聚合呈现，支持直接查看名下所有定时巡检、Webhook 入口、近期运行状态与错误率；
  - 禁用或删除数字员工时，API 返回受影响的名下活跃 `schedules` / `webhooks` / `entity_watches` 清单，并按操作者确认显式挂起（`paused_by_manager_disable`），避免孤儿入口持续报错。

### 3.4 内置样板角色模板：`Safe Read-Only Investigator`（安全只读排查员）

提供一键创建的内置模板 `safe_readonly_investigator`：

- **默认安全配置**：`autonomy_level = 'L1'`、`access_scope = 'operator_only'`（可由操作者按需放开为 `all_admitted`）、`default_scope_id = 'readonly_investigator'`（锁定纯只读能力集：允许读代码/任务/日志/工单检索/Playbook 查阅，**严格禁用 Shell 写、文件写、Git 推送与一切外部写动作**）。
- **预置 SOUL 与 Playbook**：包含「现象收集 → 变更核对 → 根因假设与证据链 → 修复建议清单（不自行改线上）」四步排查 SOP，作为团队启用首位数字员工的零风险样板。

---

## 4. 支柱二：主动治理层（Proactive Governance，DE-1）

DE-1 优先收拢并点亮 Looper 已有但尚未形成端到端体验的主动治理基础设施，确保操作者在开启自主值守前“看得清、控得住、不扰民”：

1. **`intent_rules` & `triage_settings` 完整 UI 与 CLI 闭环**：
   - 补齐 `Settings → Proactive Governance`（及对应 `loopercli intent-rules` / `triage-settings` 命令）可视化管理面：
     - 意图规则列表、新建/编辑表单、规则优先级排序、规则生效前 **Diff 与影响面预览**（直连既有 `intent_rules` 的 `_DIFF` / `_IMPACT` 契约）、历史版本查看与一键回滚；
     - 事件分流开关 `subscriptions.triage.enabled` 与每日上限 `max_turns_per_day` 配置，以及内联 **「为什么没告诉我（`triage.why`）」** 诊断查询框，输入消息/事件 ID 即可按代码确定性给出命中规则或忽略原因。
2. **一键主动值守预设（1-Click Proactive Preset）**：
   - 新增操作者专属编排接口 `POST /api/v1/proactive_governance/apply_preset`（`risk="write"`、`ActionLevel.INSIDE`，带变更预览与一键撤销）：
     - **`quiet_balanced`（稳健值守预设，推荐）**：自动配置合理默认静默时段（如本地时间 `22:30–08:30`）、每日主动打扰硬上限（默认 `daily_cap = 8`）、每日晨报聚合时间（默认 `08:45`）并启用事件分流与送达节制；
     - **`digest_only`（纯晨报汇总）**：除 `critical` 告警外全部进入次日晨报，零即时打扰；
     - 应用前向操作者展示将修改的配置键 diff，保存撤销快照支持一键还原。
3. **陈旧待办批量清理（Stale Attention Bulk-Acknowledge）**：
   - 复用既有 `looper/agents/v1_domains/attention.py` 中的 `attention_acks` 过滤与批次撤销机制（`older_than_days`、`kinds`、`batch_id`）：
     - 在 Work 与 Needs You 页面自动识别超过阈值（如 `> 7 天` 或 `> 14 天`）的可确认陈旧条目，渲染紧凑的 **「清理 N 条陈旧待办」** 快捷条；
     - 点击后按类型分组预览，一键批量确认并返回 `batch_id`，在 toast 与历史抽屉中提供一键 **撤销（Undo）**，防止陈旧待办长期堆积导致操作者对真实紧急 Gate 产生“角标麻木”。
4. **全数字员工统一工作账本（All-Employee Work Ledger）**：
   - 新增只读查询面 `POST /api/v1/work_ledger/list`（聚合 `manager_actions`、`triage_events`、`webhook_deliveries`、`proactive_deliveries`、`entity_watch_events`、`llm_records` 的只读投影视图，按 `manager_id`、`entity_key`、`outcome`、`time_range` 过滤分页）；
   - 在 Dashboard 新增 **Work Ledger（工作账本）** 视图，按时间线透明展示每位数字员工的每一次自主巡检、分流判定、已执行动作、被门禁拦截/静默跳过的条目、耗时与费用，建立长期放权的信任基础。

---

## 5. 支柱三：全局路由 Phase 3 — 统一 `InboundEvent` 总线与双向连接器

### 5.1 统一 `InboundEvent` 类型化总线

兑现 `global-message-routing-v0.zh-CN.md` 规划的 Phase 3，将所有外部触发源归一化为统一数据结构 `InboundEvent`，复用同一套准入、权限剪枝、路由与审计管线：

```python
@dataclass(frozen=True)
class InboundEvent:
    event_id: str                  # 全局唯一事件 ID（用于幂等去重与追踪）
    source_kind: Literal["chat", "webhook", "schedule", "github", "connector"]
    source_id: str                 # channel_id / webhook_id / schedule_id / connector_id
    entity_key: str | None         # 归一化外部实体键，如 "github:owner/repo#pr:42"
    actor_kind: Literal["operator", "person", "bot", "system", "external_webhook"]
    actor_id: str
    trigger_kind: Literal["direct", "mention", "ambient", "event", "timer"]
    event_type: str                # 如 "pull_request.synchronize", "check_run.completed", "chat.message"
    dedupe_key: str                # 外部投递幂等键（如 X-GitHub-Delivery）
    security_profile: SecurityProfile  # 入口层声明的权限上限
    payload_fenced: str            # 已经不可信内容围栏包裹的有界内容
    occurred_at: datetime
```

- **统一管线**：`InboundEvent` → 入口验签与幂等去重 → R0 硬权限剪枝（遵循 `access_scope` 与 `SecurityProfile`）→ R1 显式点名 → R2 `routing_rules`（新增 `source_kind` / `event_type` / `entity_key_prefix` 匹配维度）→ R3 `EntityWatch` / 话题亲和（同实体正在被某员工守望时 0ms 路由回该员工）→ R4 无工具 `chat_router`（遵守 D4 差异化兜底：外部非点名事件默认 fail-closed `ignore`）。
- **向后兼容**：原生聊天通道（`legacy_bot` / `global_router`）与现有 Webhook 在不启用 Phase 3 规则前行为保持逐字节兼容。

### 5.2 原生 GitHub Issues / PR 双向连接器

模块位置：`looper/agents/connectors/github.py` + `looper/agents/v1_domains/connectors.py`：

1. **入站通道（Inbound）**：
   - 复用 Phase E2 Webhook Gateway 的 HMAC-SHA256 验签与 256 KiB 请求体上限，内置 GitHub 事件归一化器，支持 `issues`、`issue_comment`、`pull_request`、`pull_request_review`、`pull_request_review_comment`、`check_suite` / `check_run`；
   - 可选受控低频补齐轮询（针对无法配置公网 Webhook 的内网/笔记本场景，通过本机已鉴权 `gh` / GitHub App Token 仅拉取已登记仓库的增量通知）；
   - **防自激循环（Self-Loop Suppression）**：严格比对事件 `sender.login` 与连接器自身身份（及 Looper 写入标记），由自身发出的评论/标签事件仅更新指纹与审计日志，绝不重新触发新一轮分流。
2. **出站通道（Outbound）**：
   - 仅通过严格类型化的受控动作集对外写入（`add_comment`、`reply_review_comment`、`add_labels`、`remove_labels`、`request_reviewers`、`create_draft_review`）；**永不提供自动 merge PR 或 force push 动作**；
   - 每一笔出站写动作必须依次通过：① 单调安全画像检查 → ② L0–L3 × Stakes 策略判定 → ③ Fingerprint-Guarded Action Gate（如命中需审批或校验最新远端状态指纹）→ ④ 不可信外发审查（`outbound_review`）→ ⑤ `Work Ledger` 记账。

### 5.3 单调不增安全画像继承（Monotonic Security Profile Inheritance）

定义可组合的值对象 `SecurityProfile(allowed_capabilities, allowed_projects, max_stakes, allow_shell, allow_external_write, network_egress)`，实现严格的交集算子 `intersect(parent, child)`：

```text
EffectiveScope =
    Connector/Channel Cap
  ∩ Digital Employee Baseline Scope (managers.default_scope_id)
  ∩ Active Playbook Cap (manager_playbooks.scope_cap_id / max_stakes)
  ∩ EntityWatch Instance Cap (entity_watches.security_cap)
  ∩ Derived Task / Subagent Scope
```

- **代码级硬不变量**：`assert_monotonic_narrowing(parent, effective)` 在每次会话启动、Playbook 激活、EntityWatch 派发子任务以及子智能体启动前强制执行；若任何下层试图声明超出上层的能力集合、更高 `max_stakes` 或未授权项目，立即 fail-closed 抛出 `SecurityProfileViolation` 并记录 critical 告警，绝不静默放行。

---

## 6. 支柱四：引擎级持久化 `EntityWatch` 状态机与指纹防护门禁

### 6.1 持久化数据模型

新增增量迁移（规划序位 `>= 2710`，具体顺序按合入时迁移注册表分配，严禁修改既有表列）：

- **`entity_watches`**（主键 `watch_id`，唯一活跃约束 `UNIQUE (entity_key) WHERE state NOT IN ('resolved')`）：
  - `watch_id`、`entity_key`（如 `github:owner/repo#pr:42`）、`manager_id`（外键 `managers(id)`）、`connector_id`
  - `state`：`watching` | `triaging` | `waiting_gate` | `acting` | `human_takeover_paused` | `circuit_broken` | `resolved`
  - `state_fingerprint`（TEXT）：最近一次观测到的实体强指纹（如 `sha256(head_sha | updated_at | labels | check_summary)`）
  - `consecutive_strikes`（INTEGER DEFAULT 0）：连续失败/无收敛计数（`>= 3` 触发熔断）
  - `strike_reason`（TEXT DEFAULT `''`）、`paused_reason`（TEXT DEFAULT `''`）、`paused_by_actor`（TEXT DEFAULT `''`）
  - `security_cap`（JSONB）：该守望实例的额外权限收紧约束
  - `pending_gate_id`（TEXT NULL）、`last_event_at`、`next_check_at`、`created_at`、`updated_at`
- **`entity_watch_events`**（不可变状态转移与审计日志）：
  - `id`、`watch_id`、`from_state`、`to_state`、`trigger_event_id`、`fingerprint_before`、`fingerprint_after`、`reason`、`metadata`、`created_at`

### 6.2 状态机完整转移图

```mermaid
stateDiagram-v2
    [*] --> watching: Register Watch (Rule / Operator / Connector)

    watching --> triaging: InboundEvent Arrived (non-self, fingerprint changed)
    watching --> human_takeover_paused: Human Direct Activity Detected
    watching --> resolved: External Entity Closed / Merged / Operator Resolve

    triaging --> watching: Verdict = observe / ignore / no action needed
    triaging --> waiting_gate: Action Requires Approval (L1 or Stakes >= Gate)
    triaging --> acting: Action Allowed by L2/L3 Policy
    triaging --> circuit_broken: Triage Repeated Failure (strikes >= 3)

    waiting_gate --> acting: Operator Approved & Fingerprint Matches
    waiting_gate --> watching: Operator Rejected / Cancelled
    waiting_gate --> triaging: 409 fingerprint_drifted (Auto Re-Triage)
    waiting_gate --> human_takeover_paused: Human Intervened Directly
    waiting_gate --> resolved: External Entity Closed

    acting --> watching: Action Succeeded (strikes reset to 0)
    acting --> watching: Transient Failure (strikes < 3, backoff)
    acting --> circuit_broken: 3-Strike Circuit Breaker (strikes >= 3)
    acting --> human_takeover_paused: Human Takeover / Emergency Stop

    human_takeover_paused --> watching: Operator Explicit Resume
    human_takeover_paused --> resolved: External Entity Closed / Operator Resolve

    circuit_broken --> watching: Operator Explicit Reset (strikes = 0)
    circuit_broken --> resolved: Operator Resolve / Entity Closed

    resolved --> [*]
```

### 6.3 三项引擎级安全机制

1. **3-Strike 熔断器（`circuit_broken`）**：
   - 以下任意情况均递增 `consecutive_strikes`：出站动作执行失败、派生子任务以 `no_progress_loop` / 异常终态结束、动作执行后重读实体指纹未产生预期推进、连续两次 `409 fingerprint_drifted` 仍未收敛。
   - 一旦 `consecutive_strikes >= 3`：状态机原子切入 `circuit_broken`，立即停止一切自动分流与出站动作，取消未决 Gate，并通过可靠告警队列（`outbound_alert_retries`）向操作者发送带实体链接与 3 次失败摘要的高优通知。仅操作者显式调用 `entity_watches.reset` 后方可清零恢复 `watching`。
2. **人工接管自动暂停（`human_takeover_paused`）**：
   - 当连接器检测到该实体上发生**操作者或授权人工协作者的直接动作**（例如：操作者在 GitHub PR 直接发表评论、向该分支推送新提交、手动改标签，或在工作台点击「接管该实体」）：
     - 引擎立即将 `EntityWatch` 切入 `human_takeover_paused`，自动撤销尚在等待的自主行动草稿/待批 Gate，并记入 Work Ledger；
     - 后续该实体的新事件仅做只读指纹更新，**绝不抢答、绝不覆盖人工修改**，直到操作者显式交还（`entity_watches.resume`）。
3. **指纹防护审批门禁（Fingerprint-Guarded Action Gate & `409 fingerprint_drifted`）**：
   - **签发阶段**：进入 `waiting_gate` 时，引擎基于目标实体当前权威状态计算不可伪造的强指纹 `expected_fingerprint = sha256(canonical_json(entity_snapshot))`（例如 PR 的 `head_sha + base_sha + state + review_thread_digest + updated_at`），并将 `(action_type, canonical_args_digest, expected_fingerprint, expires_at)` 固化在 Gate 记录中。
   - **执行前校验（Check-Before-Act）**：操作者在 Web / `Looper.app` / iOS 批准动作后、真正执行外部写调用前的瞬间，引擎通过连接器实时回查目标实体最新权威指纹 `current_fingerprint`：
     - 若 `hmac.compare_digest(expected_fingerprint, current_fingerprint)` 为真：执行动作、记录回执并清零 strikes；
     - 若不匹配：**严格 fail-closed 拒绝执行**，向审批调用方返回确定性 HTTP `409 Conflict`：
       ```json
       {
         "error": "fingerprint_drifted",
         "watch_id": "ew-...",
         "entity_key": "github:owner/repo#pr:42",
         "expected_fingerprint": "sha256:...",
         "current_fingerprint": "sha256:...",
         "drift_summary": "PR head SHA changed from abc1234 to def5678"
       }
       ```
     - 同时将原 Gate 标记为 `expired_drifted`，将 `EntityWatch` 迁回 `triaging`（基于最新状态重新评估是否仍需动作），彻底消除“批准的是旧提交，执行落在新代码”的竞态灾难。

---

## 7. 支柱五：L0–L3 信任分级与自主权演进

### 7.1 四级自主权 × 四级动作风险（Stakes）矩阵

所有动作（平台工具、Playbook 步骤、连接器出站动作）均在代码中静态声明不可由模型篡改的 `ActionStakes`（与 Mode A/C 的代码级 `ActionEffect` 判定原则一脉相承）：

| 风险级别（Stakes） | 定义与典型动作 | **L0（纯观察）** | **L1（草稿与审批，默认）** | **L2（受控低风险自执行）** | **L3（有界自主负责人）** |
| --- | --- | --- | --- | --- | --- |
| **`low`** | 只读查询、状态同步、写 Working Scratchpad、写 Work Ledger、归入晨报 | 自动执行 | 自动执行 | 自动执行 | 自动执行 |
| **`medium`** | 可逆轻量写操作：打/去标签、创建内部待办/草稿任务、提交内部复盘草稿、非公开备注 | 拒绝（仅记录建议） | **强制 Gate 审批** | **自动执行（受频控与静默期约束）** | 自动执行 |
| **`high`** | 公开外部交互与工程写操作：发 GitHub 公开评论/Review 回复、向已有任务派发修改并推特性分支、创建 Draft PR | 拒绝 | **强制 Gate 审批** | **强制 Gate 审批** | **白名单内有界自动执行**（受预算/频控/EntityWatch 守望约束，非白名单仍走 Gate） |
| **`critical`** | 不可逆或高影响面动作：合并 PR、Force Push、删除数据/分支、改线上配置/豁免/白名单、凭据或权限变更 | 拒绝 | **强制人工 Gate（禁止跳过）** | **强制人工 Gate（禁止跳过）** | **强制人工 Gate（禁止跳过）** |

> **关键不变量**：`critical` 级别动作在任何自主等级（包括 L3）下**永远不能绕过人工 Gate**；模型自报的 `risk`/`urgency` 永远不能降低代码判定的 `Stakes`。

### 7.2 渐进升级与自动降级熔断（Graduation & Auto-Demotion）

- **升级只能由操作者显式批准（永不自动提权）**：
  - 系统基于过去 14 天 Work Ledger 数据计算只读“就绪度参考卡片”（例如：该员工在 L1 下某动作类连续 20 次草稿批准率 `>= 90%`、零安全违规、零人工紧急叫停），仅以建议卡片呈现给操作者；只有操作者在 `Managers → Trust & Autonomy` 经二次确认后才能执行 `L1 -> L2` 或 `L2 -> L3`。
- **自动降级熔断（代码自动执行，Fail-Safe）**：
  - 按 `(manager_id, action_class)` 维护滑动窗口信任健康指标，触发以下任一红线立即自动降级一级（`L3 -> L2` 或 `L2 -> L1`）并锁定冷却期（默认 72 小时）：
    1. 近 24 小时内触发 `>= 2` 次 `EntityWatch` `circuit_broken`；
    2. 近 20 次同类动作中操作者拒绝率/撤回率 `> 30%` 或收到 `>= 2` 次明确负向交付评价（`task_feedback`）；
    3. 发生任意 1 次 `SecurityProfileViolation` 或越权拒绝峰值告警；
    4. 触发外部连接器频控/预算紧急熔断（Cost Hold）。
  - 每次降级写入 `autonomy_audit_events` 并推送高优通知给操作者，说明具体触发指标与恢复条件。

---

## 8. 支柱六：分层记忆与受控自学习飞轮

### 8.1 三层记忆架构与写入边界

| 记忆层级 | 存储介质 | 权威性 | 写入权限 | 清理与修订方式 |
| --- | --- | --- | --- | --- |
| **Layer 1：Working Scratchpad（工作便签）** | PostgreSQL `manager_scratchpad_items` | 非权威、可丢弃短期上下文 | 数字员工可在自身会话内追加有界便签（单条 `<= 1 KiB`、单员工上限 `200` 条） | 夜间确定性/有界 `Tidy-up` 自动整理，带批次 **Undo** |
| **Layer 2：Operational Playbooks（操作手册）** | PostgreSQL `manager_playbooks` | 生效态 SOP（直接影响执行） | **禁止模型静默直写**；仅可生成 `playbook_diff_proposals` | 必须经操作者审阅结构化 Diff 批准后升版（`version + 1`） |
| **Layer 3：Authoritative Knowledge Vault（权威知识库）** | Obsidian Vault（经既有 `memory-write-path`） | 长期权威知识与偏好 | **禁止模型静默直写**；沿用既有 `memory_draft` / Diff 提案路径 | 必须经操作者批准后写入权威知识库 |

### 8.2 夜间有界 `Tidy-up`（带可逆 Undo）

针对 Layer 1 Working Scratchpad 的低风险自维护任务（默认关闭，随 `Proactive Governance` 或单独开关开启）：

1. **确定性规则先行（0 Token）**：
   - 自动过期清理已超过 TTL（默认 14 天）的临时便签；
   - 自动归档关联的 `EntityWatch` 已进入 `resolved` 超过 48 小时的实体便签；
   - 基于内容归一化哈希执行精确去重。
2. **有界整理与提案抽取（可选模型步骤）**：
   - 仅当待整理便签超过阈值时调用已注册的无工具使用点 `memory_tidy`（严格有界：单次最多处理 50 条便签、单员工每日最多运行 1 次、最大输出 token 封顶）；
   - 输出严格受 closed JSON schema 约束：
     - `scratchpad_ops`：仅允许对 Layer 1 便签执行合并/压缩/归档；
     - `playbook_proposals`：对重复出现 `>= 3` 次的稳定经验生成 Layer 2 Playbook Diff 提案（落入 `pending_approval` 状态，**绝不自动激活**）；
     - `knowledge_proposals`：对跨员工长期事实生成 Layer 3 权威知识 Diff 提案（落入现有待审批队列，**绝不直写 Vault**）。
3. **原子批次与一键 Undo**：
   - 每次 Tidy-up 执行前在 `scratchpad_tidy_batches` 记录完整前镜像快照（`batch_id`、`affected_rows_before`、`summary`、`expires_at = now() + 14 days`）；
   - 操作者可在 Work Ledger 或员工记忆页查看每日整理摘要，并在 14 天内一键调用 `POST /api/v1/memory_tidy/undo` 原子恢复该批次全部便签状态。

### 8.3 RFC 0001 模型可配置性强制合规

按照 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md) 要求，本架构涉及的全部模型调用点必须满足以下硬约束：

| Use ID | 类别 | 静态 `Requirement` | 说明与默认策略 |
| --- | --- | --- | --- |
| `chat_router`（既有） | Built-in | `NO_TOOLS` | 复用既有路由使用点，扩展支持 Phase 3 `InboundEvent` 路由与 `ignore` 判决 |
| `entity_triage`（新增，待注册） | Built-in | `NO_TOOLS`, `NOT_GATEWAY_TRANSLATED` | 面向 `EntityWatch` 的结构化事件分流与动作决策判定；未单独配置时 `follows chat_router` 或可独立经 `model_uses.set` 覆盖 |
| `memory_tidy`（新增，待注册） | Built-in | `NO_TOOLS` | 面向 Layer 1 Working Scratchpad 夜间整理与 Diff 提案抽取；未单独配置时 `follows memory_draft` 或可独立覆盖 |

- 全部新增使用点必须在实现 PR 中同步登记至 `looper/agents/model_uses.REGISTRY`、接入内置模式（`claude` / `deepseek` / `gemini`）映射表、并在 `Settings → Model uses` 与 `loopercli model-uses list` 中完整可见；
- 严禁在连接器、EntityWatch 引擎或 Tidy-up 任务中硬编码模型名、直接导入 Provider SDK 或绕过 Agent Profile 解析，受现有 `tests/test_model_use_launch_sites.py` 与 RFC 0001 评审清单持续守护。

---

## 9. 核心 API 契约与权限分级规划

所有新增管理与治理操作均为 `operator_only=True`，注册至 `tests/operation_levels.json`，且所有写操作自动纳入 `mobile_auth._READ_ONLY_DENIED_OPS`：

| 域 | Operation IDs | ActionLevel | 说明 |
| --- | --- | --- | --- |
| **Digital Employee Assets** | `manager_playbooks.{list,get,create,update,archive,approve_proposal}` | `INSIDE` | Playbook CRUD、版本管理与 Diff 提案审批 |
| **Proactive Governance** | `proactive_governance.{preset_preview,apply_preset,revert_preset}`、`work_ledger.list` | `INSIDE` | 一键主动预设预览/应用/回退与全员工工作账本查询 |
| **Connectors** | `connectors.{list,create,update,delete,rotate_secret,test_sync}` | `INSIDE` / `MACHINE`（`test_sync`） | GitHub Issues/PR 双向连接器配置、密钥轮换与受控连通测试 |
| **EntityWatch** | `entity_watches.{list,get,events,takeover,resume,reset,resolve}` | `INSIDE` | 守望状态机观测、人工接管/恢复、熔断复位与解决 |
| **Action Gate & Trust** | `autonomy.{get,set_level,audit_list}`、`action_gates.{list,approve,reject}` | `INSIDE` | 信任等级升降级、自动降级审计与带 `expected_fingerprint` 校验的门禁审批（漂移返回 `409 fingerprint_drifted`） |
| **Layered Memory Tidy** | `memory_tidy.{settings_get,settings_update,run_now,batches_list,undo}` | `INSIDE` | 夜间 Working Scratchpad 整理配置、手工触发与一键 Undo |

---

## 10. 分阶段落地路线图与验收标准

| 阶段 | 交付范围 | 核心自动化与实机验收标准 |
| --- | --- | --- |
| **`DE-1`（主动治理优先）** | `intent_rules` & `triage_settings` 完整 UI/CLI、1-Click Proactive Preset、Stale Attention Bulk-Ack + Undo、All-Employee Work Ledger | 前后端单测覆盖预设应用/回退、陈旧待办批量确认与撤销、Work Ledger 分页筛选；真实临时服务验证静默时段与每日上限生效且零误打扰 |
| **`DE-2`（数字员工实体）** | `managers.soul_spec`、`manager_playbooks` 迁移与两阶段按需加载、名下 Schedules/Webhooks 归属联动、`Safe Read-Only Investigator` 模板 | 迁移可逆测试、按需加载不撑爆上下文断言、只读模板拒绝一切写工具调用（0 逃逸）、禁用员工联动挂起名下资产 |
| **`DE-3`（统一总线与实体守望）** | Phase 3 `InboundEvent` 总线、GitHub Issues/PR 双向连接器、单调安全画像交集强制、`EntityWatch` 持久化状态机（3-strike + 人工接管暂停 + `409 fingerprint_drifted` Gate） | 状态机全转移与并发漂移 `409` 单测、防自激循环测试、子层级提权 100% 抛出 `SecurityProfileViolation`、临时服务端到端回放 GitHub Webhook 闭环 |
| **`DE-4`（信任分级与自学习飞轮）** | L0–L3 × 4-Stakes 策略引擎、自动降级熔断器、Working Scratchpad 夜间有界 `Tidy-up` + Undo、Playbook/Knowledge Diff 审批流、RFC 0001 新使用点注册 | `critical` 动作在 L3 下 100% 强制走 Gate、自动降级红线单测、Tidy-up 批次 Undo 逐行还原验证、`test_model_use_launch_sites.py` 与 RFC 0001 检查清单 100% 通过 |
