# ERD: Looper M1（v2.16.0）AI-Native 人机协作原语与代码级自治门禁

- **状态**：已定稿，可供 4 条并行轨道直接进入编码
- **目标版本**：`v2.16.0`（M1）
- **基线提交**：`origin/main`（最新数据库迁移 `2830: bot_operational_memory`）
- **适用范围**：
  - Track A（Migration `2840`）：`Work Items` 统一账本、人话 `Needs You` 决策卡、强唤醒 `Waiting`
  - Track B（Migration `2850`）：事件驱动 `Automations`、`--precheck` 零 Token 门控、开箱即用 `watch-pr / watch-mr`
  - Track C（Migration `2860`）：平台助手代码级契约门禁（`repo_merge_policies`、`merge_preapprovals`、`change_packages`、`decision_ledger`）
  - Track D（遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)）：Web 工作台 + 飞书交互卡片 + macOS Desktop + iOS（`LooperKit`）统一适配

---

## 1. 背景、问题与设计原则

### 1.1 现状痛点（基于仓库代码实证）

1. **待办与人机决策面割裂，易重复弹窗/重复通知**：
   - 当前用户待处理事项分散在 3 套独立存储与视图中：`looper/agents/attention.py`（14 类 `KINDS` 只读聚合）、`looper/db/user_gates.py`（`task_user_gates` 任务级讨论门禁）与 `looper/db/ledger.py`（`ledger_items` / `ledger_events`）。
   - 同一业务事项（例如一个任务卡在 User Gate 或待确认操作）既可能出现在 `gates` / `confirmations`，又可能出现在 `ledger` 或聊天消息提醒中，缺少统一的单一真相面（Single Source of Truth）与去重主键。
   - 现有 `Needs You` / 门禁提问未在代码层强制限制文案长度与机器符号泄露，Agent 偶尔将内部 `task_id`、commit SHA、内部代号或本机路径直接暴露给用户。
   - 任务或事项进入等待态后缺少强制唤醒源绑定，外部事件丢失时容易形成永久挂起的“僵尸等待”。
2. **定时与事件自动化割裂，缺乏零 Token 前置门控与原 Worker 续轮闭环**：
   - `schedules`（`looper/db/schema.sql`）已具备 `gate_command`（`looper/agents/schedule_gate.py`），但面向 Cron 任务；`entity_watches`（`looper/db/migrations/digital_employee_autonomy.py` + `looper/agents/entity_watch_poller.py`）支持 PR 指数退避轮询，但未与事件驱动 Automation、同主题折叠 run、一次性带截止时间的等待（`once=true` + `deadline_at`）统一建模。
   - 收到 PR CI 失败或评审评论后，缺少开箱即用的 `watch-pr / watch-mr` 模板将变更请求定向发回**原 Live Worker**（`LiveWorkerPool.send_to_worker`），导致经常新开 Worker 重复读仓、浪费上下文，且缺少 `max_fix_attempts = 2` 硬熔断与入站发送者权限白名单校验。
3. **自治与合并边界依赖 Prompt 自觉，缺少代码级契约门禁**：
   - `looper/agents/v1_domains/task_git_pr.py` 已有 `tasks.git_commit_push`、`tasks.pr_create`、`tasks.pr_status`，`looper/db/digital_employee_autonomy.py` 已有 `manager_trust_policies`（`L0_suggest` ~ `L3_silent`），但缺少按仓库固化的合并策略、结构化方案预授权框（`allowed_paths`）、交付包 CI 实跑硬校验（`executed_ci_jobs_count > 0`）以及无依据自主决策自动降档的代码级强制拦截。

### 1.2 核心设计原则

1. **代码级强制，不依赖 Prompt 自觉**：人话校验、Waiting 唤醒源绑定、`--precheck` 零 Token 门控、PR 发送者白名单、合并策略/CI/路径越界/无依据降档全部在 Python 服务层与 PostgreSQL 约束层硬执行。
2. **默认关闭基线守卫（Default-Off Guard）**：所有改变既有 Manager Prompt、Tool 列表、`/api/v1/attention/summary` 行为或默认执行路径的新能力，全部受 `system_settings` 开关控制且默认 `false`（详见 §8），确保未开启安装保持既有冻结快照字节级一致。
3. **零新增未注册 LLM 调用（遵循 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)）**：Track A / B / C 全部为确定性代码状态机与校验引擎，不新增任何模型调用点；若未来扩展 LLM 辅助分类，必须先注册 `looper.agents.model_uses.REGISTRY`。
4. **4 条零文件重叠并行实现轨道**：Migration 拆分为 `2840`（Track A）、`2850`（Track B）、`2860`（Track C），v1 Domain 拆分为独立模块自动发现（`looper/agents/v1_domains/__init__.py`），确保 4 个 Worker 可同时并行开发互不冲突。

---

## 2. 总体架构与四轨协作关系

```mermaid
flowchart LR
    subgraph External["外部事件与人机入口"]
        WH["Webhook / GitHub PR / Cron"]
        UI["Web / macOS / iOS / 飞书卡片"]
    end

    subgraph TrackB["Track B: Automations (Migration 2850)"]
        PRE["--precheck 受控脚本\n(非0退出 = skipped_precheck, 0 Token)"]
        FOLD["subject_key 折叠 & once 7d 超时"]
        WPR["watch-pr / watch-mr\n(原 Worker 续轮, max_fix=2 熔断)"]
    end

    subgraph TrackC["Track C: Contract Gates (Migration 2860)"]
        POL["repo_merge_policies\n(默认 confirm_each)"]
        PKG["change_packages\n(CI>0 / review_clean / allowed_paths)"]
        DEC["decision_ledger\n(basis_kind=none 自动降一档)"]
    end

    subgraph TrackA["Track A: Work Items 统一账本 (Migration 2840)"]
        WI["work_items + events + links\n(乐观锁 version + 单一真相面)"]
        NY["Needs You 决策卡\n(asks[] 人话校验器)"]
        WAIT["Waiting 强唤醒绑定\n(wake_source / 默认 72h 回查)"]
    end

    subgraph TrackD["Track D: 多端统一适配 (RFC 0003)"]
        WEB["Web Drawer & Needs You Card"]
        LARK["飞书交互卡片 card_actions"]
        NATIVE["macOS Desktop & iOS LooperKit"]
    end

    WH --> PRE --> FOLD --> WPR
    WPR -- "熔断 / 越权" --> NY
    PKG -- "策略拒绝 / 安全或行为变更 / 路径越界" --> NY
    DEC -- "降档至 L1_confirm" --> NY
    WI --> WEB & LARK & NATIVE
    UI --> WEB & LARK & NATIVE
    WEB & LARK & NATIVE -- "work_items.answer" --> WI
    WI -- "唤醒原会话 / Worker" --> WPR
```

---

## 3. Track A：统一 `Work Items` 账本 + 人话 `Needs You` 决策卡 + 强唤醒 `Waiting`

### 3.1 数据库设计（Migration `2840`：`work_items_and_needs_you`）

新建独立迁移文件：`looper/db/migrations/work_items_and_needs_you.py`
- `name = "work_items_and_needs_you"`
- `order = pending_order = 2840`
- 遵循 `looper/db/migrations/__init__.py` 自动发现协议，实现 `fresh_ddl`、`rollback_ddl`、`async def pending(conn) -> bool` 与 `async def apply(conn, *, sql: str, state: str) -> bool`。

#### 3.1.1 `work_items` 表

```sql
CREATE TABLE IF NOT EXISTS work_items (
    item_id            TEXT PRIMARY KEY,                -- 'wi_' || 12位小写hex，如 wi_a1b2c3d4e5f6
    title              TEXT NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 200),
    summary            TEXT NOT NULL DEFAULT '',        -- 面向用户的简洁背景说明（<= 2000 字符）
    status             TEXT NOT NULL DEFAULT 'planned'
                       CHECK (status IN (
                           'planned', 'in_progress', 'waiting',
                           'needs_you', 'done', 'cancelled'
                       )),
    priority           TEXT NOT NULL DEFAULT 'normal'
                       CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    manager_id         TEXT NOT NULL DEFAULT 'manager'
                       REFERENCES managers(id) ON DELETE RESTRICT,
    project_id         TEXT NULL REFERENCES projects(id) ON DELETE SET NULL,
    session_key        TEXT NULL,                       -- 关联会话键（workspace:* / task:* / operator:*）
    worker_dispatch_id TEXT NULL,                       -- 关联 Live Worker dispatch_id（便于回答后定向唤醒）

    -- 单一真相面桥接键（用于对 UserGate / Attention / Ledger / ChangePackage 去重）
    source_kind        TEXT NULL CHECK (source_kind IS NULL OR source_kind IN (
                           'user_gate', 'ledger', 'attention', 'automation',
                           'watch_pr', 'contract_gate', 'manual'
                       )),
    source_ref         TEXT NULL,                       -- 如 gate step_id / ledger L-0012 / watch_id / pkg_id

    -- 人话 Needs You 决策卡载荷（status = 'needs_you' 时必须非空且通过确定性校验器）
    asks_json          JSONB NOT NULL DEFAULT '[]'::jsonb
                       CHECK (jsonb_typeof(asks_json) = 'array'),
    answers_json       JSONB NOT NULL DEFAULT '[]'::jsonb
                       CHECK (jsonb_typeof(answers_json) = 'array'),
    needs_you_since    TIMESTAMPTZ NULL,

    -- Waiting 强唤醒绑定（status = 'waiting' 时强约束至少绑定唤醒源或明确唤醒时间）
    wake_source_kind   TEXT NULL CHECK (wake_source_kind IS NULL OR wake_source_kind IN (
                           'automation', 'watch', 'webhook', 'timer'
                       )),
    wake_source_id     TEXT NULL,
    wake_at            TIMESTAMPTZ NULL,                -- 默认 now() + interval '72 hours'
    wake_reason        TEXT NOT NULL DEFAULT '',
    wake_fired_at      TIMESTAMPTZ NULL,

    -- 乐观锁与审计
    version            INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_by         TEXT NOT NULL DEFAULT 'system',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at          TIMESTAMPTZ NULL,

    CONSTRAINT work_items_source_pair_check
        CHECK ((source_kind IS NULL) = (source_ref IS NULL)),
    CONSTRAINT work_items_waiting_wake_check
        CHECK (
            status <> 'waiting'
            OR (wake_at IS NOT NULL AND (wake_source_kind IS NOT NULL OR wake_source_id IS NULL))
        ),
    CONSTRAINT work_items_needs_you_asks_check
        CHECK (status <> 'needs_you' OR jsonb_array_length(asks_json) >= 1)
);

-- 活跃项单一真相面去重索引：同一 (source_kind, source_ref) 仅允许存在 1 条未终结 Work Item
CREATE UNIQUE INDEX IF NOT EXISTS uq_work_items_active_source
    ON work_items (source_kind, source_ref)
    WHERE source_kind IS NOT NULL AND status NOT IN ('done', 'cancelled');

CREATE INDEX IF NOT EXISTS idx_work_items_status_updated
    ON work_items (status, priority, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_work_items_manager_status
    ON work_items (manager_id, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_work_items_waiting_wake_at
    ON work_items (wake_at ASC)
    WHERE status = 'waiting' AND wake_at IS NOT NULL;
```

#### 3.1.2 `work_item_events` 表（追加式不可变事件流）

```sql
CREATE TABLE IF NOT EXISTS work_item_events (
    event_id           BIGSERIAL PRIMARY KEY,
    item_id            TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    event_type         TEXT NOT NULL CHECK (event_type IN (
                           'created', 'updated', 'status_changed', 'commented',
                           'linked', 'unlinked', 'asked', 'answered',
                           'wake_scheduled', 'wake_fired', 'synced_from_source'
                       )),
    actor_kind         TEXT NOT NULL CHECK (actor_kind IN ('user', 'agent', 'system', 'channel')),
    actor_id           TEXT NOT NULL DEFAULT '',
    via                TEXT NOT NULL DEFAULT 'api'
                       CHECK (via IN ('dashboard', 'lark', 'telegram', 'cli', 'api', 'desktop', 'ios', 'system')),
    from_status        TEXT NULL,
    to_status          TEXT NULL,
    payload_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(payload_json) = 'object'),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_work_item_events_item_time
    ON work_item_events (item_id, event_id DESC);
```

#### 3.1.3 `work_item_links` 表（多态关联图）

```sql
CREATE TABLE IF NOT EXISTS work_item_links (
    link_id            BIGSERIAL PRIMARY KEY,
    item_id            TEXT NOT NULL REFERENCES work_items(item_id) ON DELETE CASCADE,
    target_kind        TEXT NOT NULL CHECK (target_kind IN (
                           'task', 'session', 'worker_dispatch', 'user_gate',
                           'ledger', 'pr', 'automation', 'watch', 'change_package', 'url'
                       )),
    target_ref         TEXT NOT NULL CHECK (char_length(btrim(target_ref)) BETWEEN 1 AND 512),
    relation           TEXT NOT NULL DEFAULT 'related'
                       CHECK (relation IN ('owns', 'blocks', 'blocked_by', 'woken_by', 'produced', 'related')),
    metadata_json      JSONB NOT NULL DEFAULT '{}'::jsonb
                       CHECK (jsonb_typeof(metadata_json) = 'object'),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (item_id, target_kind, target_ref, relation)
);

CREATE INDEX IF NOT EXISTS idx_work_item_links_target
    ON work_item_links (target_kind, target_ref);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS work_item_links;
DROP TABLE IF EXISTS work_item_events;
DROP TABLE IF EXISTS work_items;
```

### 3.2 状态机与乐观锁（`version`）

合法状态集合：`planned | in_progress | waiting | needs_you | done | cancelled`。

| 当前状态 | 允许迁移至 | 额外硬前置条件 |
| --- | --- | --- |
| `planned` | `in_progress`, `waiting`, `needs_you`, `done`, `cancelled` | 转 `waiting` 需唤醒绑定；转 `needs_you` 需合法 `asks[]` |
| `in_progress` | `waiting`, `needs_you`, `done`, `cancelled`, `planned` | 同上 |
| `waiting` | `in_progress`, `needs_you`, `done`, `cancelled` | 离开 `waiting` 时记录 `wake_fired_at`（若由唤醒触发） |
| `needs_you` | `in_progress`, `waiting`, `done`, `cancelled` | 正常通过 `work_items.answer` 提交答案后自动转 `in_progress` |
| `done` | `in_progress`（仅限显式 reopen） | 否则返回 `ErrorCode.CONFLICT` |
| `cancelled` | `planned`（仅限显式 reopen） | 否则返回 `ErrorCode.CONFLICT` |

- **乐观锁**：所有写操作（`update` / `set_status` / `answer` / `done` / `cancel`）支持 `expected_version: int`（可选；提供时 `UPDATE ... WHERE item_id = $1 AND version = $2 SET version = version + 1`）。版本不匹配时返回 HTTP `409` / `ErrorCode.CONFLICT`（`reason: "version_mismatch"`，附带当前 `current_version`）。

### 3.3 单一真相面收敛：与 `Attention` / `UserGate` / `CompletionLedger` 的双向桥接与去重

当系统开关 `work_items.enabled = true` 时，启用如下收敛与去重规则：

1. **写入侧桥接（幂等 Upsert）**：
   - **`UserGate` → `WorkItem`**：当 `gate_service` 打开一个需要用户回复的 Gate（`state IN ('open', 'discussing')`）时，调用 `work_items_service.upsert_from_source(source_kind='user_gate', source_ref=step_id, ...)`，将 Gate 的未关闭问题映射为 `asks[]`（经过 §3.4 校验与清洗），状态置为 `needs_you`。当用户在 `WorkItem` 提交 `work_items.answer` 时，事务内反向调用 `gate_service.post_message(...)` 推进原 Gate；反之当原 Gate 被直接关闭（`passed`/`cancelled`/`skipped`）时，自动将对应 `WorkItem` 推进至 `done`/`cancelled`。
   - **`CompletionLedger` → `WorkItem`**：对 `ledger_items` 中 `source_kind IS NULL AND status = 'open'` 且需要用户决策/待办的条目，通过 `source_kind='ledger', source_ref=L-xxxx` 映射为 `WorkItem`；在 `WorkItem` 执行 `done`/`cancel` 时同步调用 `db_ledger.apply(..., action='close'|'cancel')`。
   - **`Attention` 聚合去重**：`looper/agents/attention.py` 在 `work_items.enabled = true` 时：
     - 读取所有活跃 `needs_you` 状态的 `WorkItem`，建立 `covered_sources = {(row.source_kind, row.source_ref)}` 集合；
     - 在输出 `gates` section 时，剔除 `step_id` 已在 `covered_sources[('user_gate', step_id)]` 中的项；
     - 在输出 `ledger` section 时，剔除 `L-xxxx` 已在 `covered_sources[('ledger', ref)]` 中的项；
     - 在 `attention.summary` 新增 `work_items` section（仅在 `work_items.enabled = true` 时出现，默认关闭时完全不出现以保持旧快照兼容），通知下发器（Web 胶囊 / 飞书卡片 / macOS 通知 / iOS APNs）对同一 `(source_kind, source_ref)` 只发送一次通知，彻底杜绝双弹窗。

### 3.4 人话 `Needs You` 契约与确定性校验器

#### 3.4.1 `asks[]` 与 `answers[]` 数据结构

每条 `ask` 对象（闭集 Schema，上限 `1 <= len(asks) <= 5`）：
```json
{
  "id": "q1",
  "question": "PR 测试失败已尝试自动修复 2 次仍未通过，希望怎么处理？",
  "options": [
    {"key": "retry", "label": "继续让原工程师排查", "description": "额外增加 1 次修复预算"},
    {"key": "takeover", "label": "我来手动接管", "description": "暂停自动监控并保留分支"},
    {"key": "close", "label": "暂不合并，先搁置", "description": "标记本事项为已取消"}
  ],
  "recommended_index": 0,
  "multi_select": false,
  "allow_free_text": true
}
```

字段约束：
- `id`：`^[a-z0-9_-]{1,32}$`，在同一次 `asks[]` 内唯一；
- `question`：去除首尾空白后 `1 <= len <= 140` 字符；
- `options`：数组，长度 `0..5`（为 `0` 时 `allow_free_text` 必须为 `true`）；每个选项 `label` 长度 `1..40` 字符，`description` 可选且 `<= 120` 字符；
- `recommended_index`：`int | null`，非空时必须在 `[0, len(options) - 1]` 范围内；
- `multi_select`：布尔值，默认 `false`；
- `allow_free_text`：布尔值，默认 `true`。

#### 3.4.2 确定性防泄露校验器（`looper/agents/work_items_validator.py`）

任何写入 `asks[]`（`create` / `update` / `set_status(needs_you)`）均在持久化前同步执行 `validate_needs_you_asks(asks)`，发现以下任一模式即拒绝并返回 `ErrorCode.INVALID`（附带 `violations: [{ask_id, field, code, sample}]`）：

| 违规码（`code`） | 确定性检测规则（Regex / 长度） | 拦截目标示例 |
| --- | --- | --- |
| `question_too_long` | `len(question.strip()) > 140` | 超长技术日志粘贴进问题 |
| `leaks_internal_id` | `\b(?:task|dispatch|ctx|sess|wi|whd|aut|run|pkg|dec)_[a-zA-Z0-9]{6,}\b` 或 `\bL-\d{4,}\b` | `task_62b25a117631`、`dispatch_9f1a2b`、`L-0012` |
| `leaks_uuid` | `\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b` | 会话或对象 UUID |
| `leaks_commit_sha` | `\b(?=[0-9a-f]{7,40}\b)(?=.*\d)(?=.*[a-f])[0-9a-f]{7,40}\b` | `fdcb08436`、40 位 Git SHA |
| `leaks_internal_tag` | `\b(?:MR|ADR|PR)-\d+\b`（注：`PR #123` 允许，仅拦截工作流内部编号 `MR-1` / `ADR-2`）或 `\b[BS]\d{1,2}\b` 独立评审代号 | `ADR-3`、`B1`、`S2` |
| `leaks_local_path` | `(?:^|[\s(\['"])(?:/Users/|/home/|/var/folders/|C:\\Users\\)` | 本机绝对路径 |

> **说明**：技术细节（commit SHA、分支名、PR URL、失败日志链接）允许放在 `work_item_links` 或折叠的 `summary` / 详情区，绝不允许污染面向人类快速拍板的 `asks[].question` 与 `options[].label`。

#### 3.4.3 回答提交与自动唤醒闭环

调用 `work_items.answer` 后（事务内）：
1. 校验 `item.status == 'needs_you'`（否则 `ErrorCode.CONFLICT`）与 `answers[]` 覆盖每个必答 `ask.id`（单选校验 1 项，多选校验 `>=1` 项，自由文本需 `allow_free_text=true`）。
2. 写入 `answers_json`，追加 `work_item_events(event_type='answered')`，默认将状态迁移为 `in_progress`（允许调用方显式指定 `next_status: 'in_progress' | 'done' | 'cancelled'`）。
3. 事务提交后，异步触发唤醒器 `wake_work_item_owner(item, answers)`：
   - 若 `worker_dispatch_id` 非空且对应 Live Worker 仍可续轮，优先通过 `LiveWorkerPool.send_to_worker(...)` 投递结构化用户决策；
   - 否则若 `session_key` 非空，向所属 `ManagerAgent` 会话发布 `MessageEnvelope` 唤醒继续推进；
   - 若关联了 `source_kind='user_gate'`，同步调用 `gate_service.post_message(...)`。

### 3.5 `Waiting` 强唤醒绑定与防僵尸巡检

- 调用 `work_items.set_status(status='waiting', ...)` 时：
  1. 必须提供 `wake_source_kind`（`automation | watch | webhook | timer`）与对应 `wake_source_id`（`timer` 模式可省略 `wake_source_id` 但必须提供 `wake_at`）；
  2. 当 `wake_source_kind IN ('automation', 'watch', 'webhook')` 时，代码层校验目标对象存在且处于启用/活跃态（否则返回 `ErrorCode.INVALID`, `reason: "wake_source_not_active"`）；
  3. 若未显式传入 `wake_at`，服务端强制补齐默认兜底唤醒时间 `wake_at = now() + 72 hours`（3 天），写入 `work_item_events(event_type='wake_scheduled')`。
- **后台防僵尸巡检（`WorkItemWakeSweeper`）**：
  - 每 `60s` 扫描 `status = 'waiting' AND wake_at <= now()` 的条目（每次批量最多 50 条，加 `FOR UPDATE SKIP LOCKED` 防重入）；
  - 到期后自动将条目状态回切为 `in_progress`（或当 `wake_reason` 标注需人工确认时转为 `needs_you`），记录 `wake_fired_at = now()` 与 `work_item_events(event_type='wake_fired')`，并唤醒关联会话/Manager 进行主动回查，彻底杜绝僵尸挂起。

### 3.6 API 与 `loopercli` 契约（`looper/agents/v1_domains/work_items.py`）

全部路由通过 `looper/agents/v1_domains/work_items.py` 自动发现注册，`loopercli` 自动映射为 `loopercli work-items <action>`：

| Operation ID | HTTP 路由 | Risk | ActionLevel | Read-Only Mobile | 核心请求字段 | 核心响应字段 |
| --- | --- | --- | --- | --- | --- | --- |
| `work_items.create` | `POST /api/v1/work_items/create` | `write` | `INSIDE` | 拒绝 | `title`, `summary?`, `status?`, `priority?`, `manager_id?`, `project_id?`, `session_key?`, `worker_dispatch_id?`, `source_kind?`, `source_ref?`, `asks?`, `wake_source_kind?`, `wake_source_id?`, `wake_at?`, `links?` | `{item, created}` |
| `work_items.list` | `POST /api/v1/work_items/list` | `read` | `INSIDE` | 允许 | `status?[]`, `manager_id?`, `project_id?`, `needs_you_only?`, `limit? (<=100)`, `cursor?` | `{items, total, next_cursor}` |
| `work_items.get` | `POST /api/v1/work_items/get` | `read` | `INSIDE` | 允许 | `item_id`, `include_events?`, `include_links?` | `{item, events?, links?}` |
| `work_items.update` | `POST /api/v1/work_items/update` | `write` | `INSIDE` | 拒绝 | `item_id`, `expected_version?`, `title?`, `summary?`, `priority?`, `asks?`, `wake_at?` | `{item}` |
| `work_items.comment` | `POST /api/v1/work_items/comment` | `write` | `INSIDE` | 拒绝 | `item_id`, `text (1..4000)`, `via?` | `{event}` |
| `work_items.link` | `POST /api/v1/work_items/link` | `write` | `INSIDE` | 拒绝 | `item_id`, `target_kind`, `target_ref`, `relation?`, `metadata?` | `{link}` |
| `work_items.set_status` | `POST /api/v1/work_items/set_status` | `write` | `INSIDE` | 拒绝 | `item_id`, `status`, `expected_version?`, `asks?`, `wake_source_kind?`, `wake_source_id?`, `wake_at?`, `wake_reason?`, `note?` | `{item, event}` |
| `work_items.answer` | `POST /api/v1/work_items/answer` | `write` | `INSIDE` | 拒绝 | `item_id`, `answers[]`, `expected_version?`, `next_status?`, `via?` | `{item, event, woke}` |
| `work_items.done` | `POST /api/v1/work_items/done` | `write` | `INSIDE` | 拒绝 | `item_id`, `expected_version?`, `resolution?` | `{item, event}` |
| `work_items.cancel` | `POST /api/v1/work_items/cancel` | `write` | `INSIDE` | 拒绝 | `item_id`, `expected_version?`, `reason?` | `{item, event}` |

- **SSE 事件**：每次状态变更或 `needs_you` 写入后，通过现有实时总线发布 `work_item.updated` 与 `work_item.needs_you` 事件（载荷：`{item_id, status, version, manager_id, title, needs_you_count}`）。

---

## 4. Track B：事件驱动 `Automations` + `--precheck` 零 Token 门控 + `watch-pr / watch-mr`

### 4.1 数据库设计（Migration `2850`：`event_automations_and_watch_pr`）

新建独立迁移文件：`looper/db/migrations/event_automations_and_watch_pr.py`
- `name = "event_automations_and_watch_pr"`
- `order = pending_order = 2850`

#### 4.1.1 `automations` 表

```sql
CREATE TABLE IF NOT EXISTS automations (
    automation_id        TEXT PRIMARY KEY,              -- 'aut_' || 12位小写hex
    name                 TEXT NOT NULL CHECK (char_length(btrim(name)) BETWEEN 1 AND 160),
    kind                 TEXT NOT NULL CHECK (kind IN ('cron', 'event', 'watch_pr', 'once')),
    enabled              BOOLEAN NOT NULL DEFAULT true,
    manager_id           TEXT NOT NULL DEFAULT 'manager'
                         REFERENCES managers(id) ON DELETE RESTRICT,
    project_id           TEXT NULL REFERENCES projects(id) ON DELETE SET NULL,

    -- 触发配置
    cron                 TEXT NULL,                     -- kind='cron' 时必填
    timezone             TEXT NOT NULL DEFAULT 'UTC',
    event_source         TEXT NULL CHECK (event_source IS NULL OR event_source IN (
                             'webhook', 'entity_watch', 'internal_bus', 'work_item'
                         )),
    event_filter_json    JSONB NOT NULL DEFAULT '{}'::jsonb
                         CHECK (jsonb_typeof(event_filter_json) = 'object'),

    -- 零 Token 受控脚本前置门控（--precheck）
    precheck_command     TEXT NULL,
    precheck_timeout_sec INTEGER NOT NULL DEFAULT 30 CHECK (precheck_timeout_sec BETWEEN 1 AND 300),
    precheck_work_dir    TEXT NOT NULL DEFAULT '',

    -- 主题折叠与一次性等待（once + deadline_at）
    subject_key_template TEXT NOT NULL DEFAULT '',      -- 如 'pr:{repo}#{number}'
    once                 BOOLEAN NOT NULL DEFAULT false,
    deadline_at          TIMESTAMPTZ NULL,              -- once=true 且未传时默认 now() + 7 days
    fired_once_at        TIMESTAMPTZ NULL,

    -- 投递目标与 watch_pr 原 Worker 绑定
    target_session_key   TEXT NULL,
    origin_dispatch_id   TEXT NULL,                     -- watch_pr 绑定的原 Live Worker dispatch_id
    work_item_id         TEXT NULL,                     -- 可选绑定 Track A work_items.item_id
    prompt_template      TEXT NOT NULL DEFAULT '',

    -- watch_pr / 安全门控参数
    entity_ref           TEXT NULL,                     -- 如 'owner/repo#123'
    max_fix_attempts     INTEGER NOT NULL DEFAULT 2 CHECK (max_fix_attempts BETWEEN 1 AND 10),
    fix_attempts_used    INTEGER NOT NULL DEFAULT 0 CHECK (fix_attempts_used >= 0),
    who_can_ask_json     JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(who_can_ask_json) = 'array'),
    owner_gate           BOOLEAN NOT NULL DEFAULT true, -- 强制校验发送者白名单 / 仓库 owner

    -- 调度元数据
    next_fire_at         TIMESTAMPTZ NULL,
    last_fired_at        TIMESTAMPTZ NULL,
    metadata_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_automations_enabled_next
    ON automations (enabled, next_fire_at ASC)
    WHERE enabled = true AND next_fire_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_automations_once_deadline
    ON automations (deadline_at ASC)
    WHERE enabled = true AND once = true AND fired_once_at IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_automations_active_watch_pr
    ON automations (manager_id, entity_ref)
    WHERE kind = 'watch_pr' AND enabled = true AND entity_ref IS NOT NULL;
```

#### 4.1.2 `automation_runs` 表

```sql
CREATE TABLE IF NOT EXISTS automation_runs (
    run_id               TEXT PRIMARY KEY,              -- 'arun_' || 12位小写hex
    automation_id        TEXT NOT NULL REFERENCES automations(automation_id) ON DELETE CASCADE,
    subject_key          TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL CHECK (status IN (
                             'pending', 'running', 'skipped_precheck',
                             'folded', 'succeeded', 'failed',
                             'circuit_broken', 'denied_sender', 'timed_out'
                         )),
    trigger_reason       TEXT NOT NULL DEFAULT '',      -- cron / event / deadline / manual / watch_pr_ci_fail / watch_pr_review
    folded_count         INTEGER NOT NULL DEFAULT 0 CHECK (folded_count >= 0),
    folded_events_json   JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(folded_events_json) = 'array'),
    precheck_exit_code   INTEGER NULL,
    precheck_stdout_tail TEXT NOT NULL DEFAULT '',
    precheck_stderr_tail TEXT NOT NULL DEFAULT '',
    llm_tokens_used      INTEGER NOT NULL DEFAULT 0 CHECK (llm_tokens_used >= 0),
    target_ref           TEXT NOT NULL DEFAULT '',      -- dispatch:<id> / session:<key> / work_item:<id>
    error                TEXT NOT NULL DEFAULT '',
    started_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at          TIMESTAMPTZ NULL
);

CREATE INDEX IF NOT EXISTS idx_automation_runs_aut_time
    ON automation_runs (automation_id, started_at DESC);

-- 同一 (automation_id, subject_key) 仅允许 1 条活跃运行中 run，实现数据库级并发重入防护
CREATE UNIQUE INDEX IF NOT EXISTS uq_automation_runs_active_subject
    ON automation_runs (automation_id, subject_key)
    WHERE subject_key <> '' AND status IN ('pending', 'running');
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS automation_runs;
DROP TABLE IF EXISTS automations;
```

### 4.2 `--precheck` 零 Token 受控脚本门控

- 直接复用现有 `looper/agents/schedule_gate.py` 的受控执行引擎（`/bin/sh -c`、独立进程组 `proc_tree.spawn`、超时后 `proc_tree.end` 全树 SIGTERM → SIGKILL、输出截断 `STDOUT_MAX_CHARS = 8000` / `STDERR_TAIL_CHARS = 2000`、`stdin=DEVNULL`）。
- 执行规则：
  1. 若 `precheck_command` 非空，在启动任何 LLM Turn / Worker Dispatch 之前同步运行该命令，注入受控环境变量 `LOOPER_AUTOMATION_ID`、`LOOPER_SUBJECT_KEY`、`LOOPER_TRIGGER_REASON`（通过 `child_env.inherited()`，绝不注入模型 API Key）。
  2. `exit_code == 0`：放行进入后续投递/续轮链路，将截断后的 `stdout` 作为只读上下文附件注入。
  3. `exit_code != 0`（含脚本主动返回 1 表示“无新变化”或超时）：记录 `automation_runs(status='skipped_precheck', precheck_exit_code=..., llm_tokens_used=0)` 并直接结束，**严格保证 0 LLM Token 消耗**。
- 安全限制：仅允许 Operator 或拥有 `ActionLevel.MACHINE` 权限的接口配置 `precheck_command`；校验 `precheck_work_dir` 位于对应 Project 工作区边界内（`git_confinement` / `paths` 校验）。

### 4.3 同主题事件折叠（`subject_key`）与一次性等待（`once` + `deadline_at`）

1. **同主题折叠（Coalescing）**：
   - 归一化 `subject_key`（最长 200 字符，复用 `webhooks_gateway` 的归一化逻辑）。
   - 触发前在事务内尝试插入 `automation_runs(status='running', subject_key=...)`；若命中 `uq_automation_runs_active_subject` 唯一冲突，则改为 `UPDATE automation_runs SET folded_count = folded_count + 1, folded_events_json = folded_events_json || $event`（上限保留最近 20 条折叠事件），不启动重复并发 run。
   - 当前活跃 run 结束时，若 `folded_count > 0`，立即以合并后的最新折叠上下文触发一次补跑（最多连续补跑 1 次防饥饿）。
2. **一次性等待（`once=true`）**：
   - 创建 `once=true` 的 Automation 时，若未指定 `deadline_at`，服务端强制赋值 `deadline_at = now() + interval '7 days'`。
   - 目标事件到达或 `deadline_at` 到期时，原子的将 `fired_once_at = now(), enabled = false` 落库，触发目标会话/Worker，并若关联了 `work_item_id`，同步将对应 Work Item 从 `waiting` 唤醒至 `in_progress`。

### 4.4 开箱即用 `watch-pr / watch-mr` 模板

在 `EntityWatchPoller`（`looper/agents/entity_watch_poller.py`）与 `inbound_bus` 之上构建开箱即用 `watch_pr` 编排器（`looper/agents/watch_pr_automation.py`）：

1. **事件监听面**：复用 `EntityWatchPoller` 指数退避轮询（`180s → 3600s`）与 Webhook 入站，覆盖 4 类事件：
   - `ci_failed`（新增失败 Check）
   - `ci_passed`（全部 Check 通过且无未解决评审）
   - `merge_conflict`（`merge_state_status == 'DIRTY'` 或 `CONFLICTING`）
   - `review_requested_changes`（新增评审评论或 `CHANGES_REQUESTED`）
2. **发送者权限白名单强制校验（`who_can_ask` / `owner_gate`）**：
   - 对每条外部评审评论 / 指令事件，先经过代码层校验器 `check_pr_sender_allowed(author, automation)`：
     - 当 `owner_gate = true` 时，仅允许仓库 owner/maintainer、PR 创建者、以及 `who_can_ask_json` 白名单内的 GitHub login（或 `entity_watches.bot_allowlist_json` 白名单机器人）触发自动修复；
     - 非白名单外部评论一律拒绝自动执行代码修改，记录 `automation_runs(status='denied_sender')`，并在不消耗修复额度的前提下，按需生成低优先级只读摘要或交由人工处理（严格封装 `[UNTRUSTED PR COMMENT]` 围栏，防 Prompt Injection）。
3. **定向发回原 Worker（避免重读仓）**：
   - 当 `ci_failed`、`merge_conflict` 或白名单 `review_requested_changes` 触发时：
     - 检查 `fix_attempts_used < max_fix_attempts`（默认硬上限 `max_fix_attempts = 2`）；
     - 若未超限：`fix_attempts_used += 1`，优先查询 `origin_dispatch_id` 对应的 Live Worker 是否存活/可续轮，调用 `LiveWorkerPool.send_to_worker(dispatch_id=origin_dispatch_id, ...)` 将精简后的失败 Check 日志片段或评审线程定向投递给**原 Worker**，保留原 Worktree 与上下文缓存；仅当原 Worker 已被永久销毁时才回退至绑定 `target_session_key` 的 Manager。
     - 若已达到硬上限（`fix_attempts_used >= max_fix_attempts`）：触发熔断，写入 `automation_runs(status='circuit_broken')`，将 `entity_watches.state` 推进至 `circuit_broken`，并调用 Track A `work_items.create(status='needs_you', source_kind='watch_pr', source_ref=automation_id, asks=[...])` 生成人话决策卡（选项：增加 1 次修复预算 / 人工接管 / 暂不合并）。
   - 当 `ci_passed` 且无未解决评审线程时：调用 Track C `contract_gates.evaluate_merge_gate(...)` 决定是自动合并、还是降级生成 `Needs You` 合并确认卡。

### 4.5 API 与 `loopercli` 契约（`looper/agents/v1_domains/automations.py`）

`loopercli` 自动映射为 `loopercli automations <action>`：

| Operation ID | HTTP 路由 | Risk | ActionLevel | Read-Only Mobile | 说明 |
| --- | --- | --- | --- | --- | --- |
| `automations.create` | `POST /api/v1/automations/create` | `write` | `MACHINE`（含 `precheck_command` 时）/ `INSIDE` | 拒绝 | 创建通用 `cron`/`event`/`once` 自动化 |
| `automations.list` | `POST /api/v1/automations/list` | `read` | `INSIDE` | 允许 | 列表查询（支持按 `kind`/`enabled`/`manager_id` 过滤） |
| `automations.get` | `POST /api/v1/automations/get` | `read` | `INSIDE` | 允许 | 详情 + 最近 20 条 `runs` |
| `automations.update` | `POST /api/v1/automations/update` | `write` | `MACHINE` / `INSIDE` | 拒绝 | 更新过滤规则、`precheck_command`、`enabled`、`who_can_ask` |
| `automations.delete` | `POST /api/v1/automations/delete` | `high` | `INSIDE` | 拒绝 | 删除自动化（需提供 `impact` 回调） |
| `automations.trigger` | `POST /api/v1/automations/trigger` | `write` | `MACHINE` / `INSIDE` | 拒绝 | 手动立即触发一次（支持 `skip_precheck: false` 默认走 precheck） |
| `automations.runs_list` | `POST /api/v1/automations/runs_list` | `read` | `INSIDE` | 允许 | 查询运行历史（含 `skipped_precheck` 与 `folded_count`） |
| `automations.watch_pr` | `POST /api/v1/automations/watch_pr` | `write` | `INSIDE` | 拒绝 | 快捷入口：一键绑定 `entity_ref` + `origin_dispatch_id` + `who_can_ask` + `max_fix_attempts(默认2)`，同时幂等写入 `entity_watches` |

---

## 5. Track C：平台助手代码级契约门禁

### 5.1 数据库设计（Migration `2860`：`contract_gates_and_decision_ledger`）

新建独立迁移文件：`looper/db/migrations/contract_gates_and_decision_ledger.py`
- `name = "contract_gates_and_decision_ledger"`
- `order = pending_order = 2860`
- （注：与 Track B 的 `2850` 分文件独立存放，避免并行开发冲突；如单批部署也可按 `2850 → 2860` 顺序零风险执行。）

#### 5.1.1 `repo_merge_policies` 表（按仓库固化合并策略）

```sql
CREATE TABLE IF NOT EXISTS repo_merge_policies (
    repo                 TEXT PRIMARY KEY,              -- 规范化 'owner/repo'（小写）
    policy               TEXT NOT NULL DEFAULT 'confirm_each'
                         CHECK (policy IN ('confirm_each', 'preapproved', 'direct')),
    require_ci_green     BOOLEAN NOT NULL DEFAULT true,
    require_review_clean BOOLEAN NOT NULL DEFAULT true,
    protected_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(protected_paths_json) = 'array'), -- 命中则强制降级 confirm_each
    updated_by           TEXT NOT NULL DEFAULT 'operator',
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
```
> **安全默认**：未配置记录的仓库在代码层恒定回退为最严策略 `confirm_each`（绝不隐式放行自动合并）。

#### 5.1.2 `merge_preapprovals` 表（方案预授权框）

```sql
CREATE TABLE IF NOT EXISTS merge_preapprovals (
    preapproval_id       TEXT PRIMARY KEY,              -- 'mpre_' || 12位小写hex
    repo                 TEXT NOT NULL,
    work_item_id         TEXT NULL,                     -- 关联批准该方案的 Work Item
    branch_pattern       TEXT NOT NULL DEFAULT 'codex/*',
    allowed_paths_json   JSONB NOT NULL DEFAULT '[]'::jsonb
                         CHECK (jsonb_typeof(allowed_paths_json) = 'array'
                                AND jsonb_array_length(allowed_paths_json) >= 1),
    acceptance_criteria  TEXT NOT NULL DEFAULT '',
    max_files_changed    INTEGER NOT NULL DEFAULT 50 CHECK (max_files_changed BETWEEN 1 AND 500),
    status               TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'consumed', 'exceeded', 'revoked')),
    approved_by          TEXT NOT NULL DEFAULT 'operator',
    expires_at           TIMESTAMPTZ NOT NULL,          -- 默认批准后 7 天过期
    consumed_by_pkg_id   TEXT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_merge_preapprovals_repo_active
    ON merge_preapprovals (repo, status, expires_at DESC)
    WHERE status = 'active';
```

#### 5.1.3 `change_packages` 表（结构化交付包）

```sql
CREATE TABLE IF NOT EXISTS change_packages (
    package_id               TEXT PRIMARY KEY,          -- 'cpkg_' || 12位小写hex
    repo                     TEXT NOT NULL,
    branch                   TEXT NOT NULL,
    head_sha                 TEXT NOT NULL CHECK (head_sha ~ '^[0-9a-f]{7,40}$'),
    pr_number                INTEGER NULL,
    pr_url                   TEXT NULL,
    task_id                  TEXT NULL,
    work_item_id             TEXT NULL,
    preapproval_id           TEXT NULL REFERENCES merge_preapprovals(preapproval_id) ON DELETE SET NULL,
    changed_paths_json       JSONB NOT NULL DEFAULT '[]'::jsonb
                             CHECK (jsonb_typeof(changed_paths_json) = 'array'),
    executed_ci_jobs_count   INTEGER NOT NULL DEFAULT 0 CHECK (executed_ci_jobs_count >= 0),
    ci_green                 BOOLEAN NOT NULL DEFAULT false,
    review_clean             BOOLEAN NOT NULL DEFAULT false,
    open_review_threads      INTEGER NOT NULL DEFAULT 0 CHECK (open_review_threads >= 0),
    behaviour_change         BOOLEAN NOT NULL DEFAULT false,
    security_relevant        BOOLEAN NOT NULL DEFAULT false,
    gate_decision            TEXT NOT NULL DEFAULT 'pending'
                             CHECK (gate_decision IN ('pending', 'allowed', 'needs_you', 'blocked', 'merged')),
    gate_reasons_json        JSONB NOT NULL DEFAULT '[]'::jsonb
                             CHECK (jsonb_typeof(gate_reasons_json) = 'array'),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_change_packages_repo_sha
    ON change_packages (repo, head_sha);
```

#### 5.1.4 `decision_ledger` 表（自主决策审计账本）

```sql
CREATE TABLE IF NOT EXISTS decision_ledger (
    decision_id          TEXT PRIMARY KEY,              -- 'dec_' || 12位小写hex
    manager_id           TEXT NOT NULL DEFAULT 'manager',
    session_key          TEXT NULL,
    work_item_id         TEXT NULL,
    action_class         TEXT NOT NULL,                 -- 如 'pr.merge', 'config.write', 'schedule.create'
    requested_level      TEXT NOT NULL
                         CHECK (requested_level IN ('L0_suggest', 'L1_confirm', 'L2_act_notify', 'L3_silent')),
    level_applied        TEXT NOT NULL
                         CHECK (level_applied IN ('L0_suggest', 'L1_confirm', 'L2_act_notify', 'L3_silent')),
    basis_kind           TEXT NOT NULL
                         CHECK (basis_kind IN ('rule', 'grant', 'precedent', 'none')),
    basis_ref            TEXT NOT NULL DEFAULT '',      -- 规则 ID / preapproval_id / 历史 decision_id
    demoted              BOOLEAN NOT NULL DEFAULT false,
    demote_reason        TEXT NOT NULL DEFAULT '',
    outcome              TEXT NOT NULL DEFAULT 'pending'
                         CHECK (outcome IN ('pending', 'executed', 'escalated_needs_you', 'denied')),
    payload_summary      JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_decision_ledger_manager_time
    ON decision_ledger (manager_id, created_at DESC);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS decision_ledger;
DROP TABLE IF EXISTS change_packages;
DROP TABLE IF EXISTS merge_preapprovals;
DROP TABLE IF EXISTS repo_merge_policies;
```

### 5.2 代码级强校验引擎（`looper/agents/contract_gates.py`）

#### 5.2.1 合并门禁硬校验算法：`evaluate_merge_gate(package, policy, preapproval)`

所有自动或半自动合并入口（新建 `tasks.pr_merge`、以及 `watch_pr` CI 全绿后的合并尝试）**必须**先通过 `evaluate_merge_gate()`，按以下确定性短路规则执行：

1. **硬底线校验（任何策略下不可豁免）**：
   - `executed_ci_jobs_count <= 0` → 拒绝（`reason: "no_ci_jobs_executed"`，防空跑/跳过 CI 假绿）；
   - `policy.require_ci_green and not package.ci_green` → 拒绝（`reason: "ci_not_green"`）；
   - `policy.require_review_clean and (not package.review_clean or package.open_review_threads > 0)` → 拒绝（`reason: "unresolved_review_threads"`）。
2. **高风险强制降级 `Needs You`（无论策略为 `preapproved` 还是 `direct`）**：
   - `package.security_relevant == True` → 强制降级 `needs_you`（`reason: "security_relevant_change"`）；
   - `package.behaviour_change == True` → 强制降级 `needs_you`（`reason: "behaviour_change_detected"`）；
   - `changed_paths` 命中 `policy.protected_paths_json`（glob 匹配，如 `looper/db/migrations/**`、`.github/workflows/**`、`looper/agents/*auth*.py`）→ 强制降级 `needs_you`（`reason: "protected_path_touched"`）。
3. **按仓库策略判定**：
   - `policy == 'confirm_each'`（默认）→ 恒定返回 `needs_you`（`reason: "repo_policy_confirm_each"`）；
   - `policy == 'preapproved'`：
     - 无有效 `active` 且未过期的 `preapproval` → 降级 `needs_you`（`reason: "no_active_preapproval"`）；
     - 存在 `changed_paths` 中任意文件不匹配 `preapproval.allowed_paths_json`（使用 `PurePosixPath.match` + 拒绝 `..` 路径穿越）或文件数超过 `max_files_changed` → 将 `preapproval.status` 置为 `exceeded` 并强制降级 `needs_you`（`reason: "preapproval_paths_exceeded"`）；
     - 全部通过 → 返回 `allowed`，合并成功后将 `preapproval.status` 原子更新为 `consumed`。
   - `policy == 'direct'` → 满足第 1、2 步后返回 `allowed`。
4. **降级动作**：当返回 `needs_you` 时，工具/API 层直接阻止合并并返回 `ErrorCode.BLOCKED`（携带 `gate_decision="needs_you"` 与 `gate_reasons`），同时自动调用 Track A 创建或更新对应 `WorkItem(status='needs_you', source_kind='contract_gate', source_ref=package_id)`。

#### 5.2.2 无依据自动降档规则：`record_and_enforce_decision(...)`

在自主动作执行前，查询 `manager_trust_policies` 得到 `requested_level`，并由调用方代码提供结构化依据 `basis_kind`（`rule | grant | precedent | none`）：

- 当 `basis_kind == 'none'` 时，**代码层强制降一档**（`demoted = True`, `demote_reason = "no_basis_auto_demote"`）：
  - `L3_silent` → `L2_act_notify`
  - `L2_act_notify` → `L1_confirm`
  - `L1_confirm` → `L0_suggest`
  - `L0_suggest` → `L0_suggest`
- 降档后若 `level_applied IN ('L0_suggest', 'L1_confirm')`，拦截自动执行并升级为 Track A `Needs You` 决策卡，写入 `decision_ledger(outcome='escalated_needs_you')`。

### 5.3 代码强校验拦截点与 API 契约（`looper/agents/v1_domains/contract_gates.py`）

- **拦截点清单**：
  1. `POST /api/v1/contract_gates/evaluate_merge` & 未来 `tasks.pr_merge` 执行前必经 `evaluate_merge_gate()`；
  2. `looper/agents/watch_pr_automation.py` 在 PR CI 通过尝试自动合并前必经 `evaluate_merge_gate()`；
  3. `ManagerOps` 自主动作派发器在执行高风险动作前必经 `record_and_enforce_decision()`。

| Operation ID | HTTP 路由 | Risk | ActionLevel | Read-Only Mobile | 说明 |
| --- | --- | --- | --- | --- | --- |
| `contract_gates.policy_get` | `POST /api/v1/contract_gates/policy_get` | `read` | `INSIDE` | 允许 | 查询仓库合并策略（无记录返回默认 `confirm_each`） |
| `contract_gates.policy_set` | `POST /api/v1/contract_gates/policy_set` | `high` | `OPERATOR` | 拒绝 | 设置仓库合并策略（仅 Operator，需 `impact` 回调） |
| `contract_gates.preapproval_create` | `POST /api/v1/contract_gates/preapproval_create` | `write` | `OPERATOR` | 拒绝 | 创建方案预授权框（`allowed_paths[]`、验收条件、有效期） |
| `contract_gates.preapproval_revoke` | `POST /api/v1/contract_gates/preapproval_revoke` | `write` | `OPERATOR` | 拒绝 | 撤销预授权框 |
| `contract_gates.preapproval_list` | `POST /api/v1/contract_gates/preapproval_list` | `read` | `INSIDE` | 允许 | 查询预授权框列表 |
| `contract_gates.package_submit` | `POST /api/v1/contract_gates/package_submit` | `write` | `INSIDE` | 拒绝 | 提交/刷新交付包（`head_sha`、`executed_ci_jobs_count`、`changed_paths` 等） |
| `contract_gates.evaluate_merge` | `POST /api/v1/contract_gates/evaluate_merge` | `write` | `INSIDE` | 拒绝 | 执行合并门禁校验并返回 `allowed | needs_you | blocked` |
| `contract_gates.decisions_list` | `POST /api/v1/contract_gates/decisions_list` | `read` | `INSIDE` | 允许 | 查询 `decision_ledger` 审计记录 |

---

## 6. Track D：Web / 飞书卡片 / macOS Desktop / iOS 统一适配（遵循 RFC 0003）

### 6.1 飞书交互卡片统一适配（`looper/agents/card_actions.py`）

- 复用现有 `card_actions` 框架（`ENABLED_KEY = "cards.actions.enabled"`、`<token>:<choice>` 签名令牌、`AUTHORIZE_SECONDS = 1.5s`、`ANSWER_SECONDS = 2.5s` 异步回写卡片、`OPEN_ID` `@` 提醒防护）：
  1. 新增卡片类型 `kind = "work_item_needs_you"`；
  2. 将 `WorkItem.asks[]` 渲染为飞书交互卡片：
     - 标题展示 `item.title`（无内部 ID/SHA），正文字段展示人话 `summary`；
     - 每个 `ask`（最多 3 个问题、每题最多 5 个选项，对齐现有 `GATE_ITEMS=3, GATE_OPTIONS=5`）渲染选项按钮，`recommended_index` 对应的按钮使用 `style="primary"` 并附「推荐」标签；
     - 按钮 `value` 仅携带 `<token>:<ask_id>:<option_key>`，绝不把业务参数塞进按钮载荷；
  3. 回调处理：`Press` 到达后，校验点击者为允许的 Operator（否则提示 `NOT_ALLOWED`）、校验卡片未过期且 `WorkItem.version` 未漂移（否则提示 `STALE`），抢占声明后直接调用 Track A `work_items_service.answer(..., via='lark')`，成功立即将飞书卡片更新为 `settled` 态（展示用户选择与「已唤醒继续执行」状态，移除按钮）。

### 6.2 Web 工作台交互设计（`web/src/`）

1. **入口与导航约束**：
   - 在 `web/src/components/global-attention-pill.tsx`（位于 `<nav>` 外部，不改动 `<nav>` 按钮顺序）聚合展示 `needs_you` Work Items 计数，点击跳转 `#work` 并打开 `Needs You` 抽屉/面板；
   - 在 `web/src/pages/work.tsx` 顶部/侧栏集成 `WorkItemsDrawer`（`web/src/components/work-items-drawer.tsx`）与 `NeedsYouCard`（`web/src/components/needs-you-card.tsx`），展示 `Needs You` / `In Progress` / `Waiting`（带倒计时唤醒徽标）三段分组；
   - 在 `Settings` 下按需挂载 `AutomationsPanel` 与 `ContractGatesPanel`（仅当对应开关开启或配置入口可见时展示，低频技术细节默认折叠）。
2. **Browser Stand-in Guard 约束**：
   - `work_items.list` 请求仅在用户打开 Work Items 抽屉或 `work_items.enabled = true` 时按需触发；若新增任何全局启动/Shell 级 `/api/v1/*` 请求，必须同步更新 `tests/test_gate_pagination_browser.py` 的 stand-in 路由，确保 `Installed runtime tests` 全绿。
3. **Independent UX Evaluator 审核检查项（合并前必过）**：
   - L1/L2 导航清晰，不破坏既有 `<nav>` 顺序与快捷键；
   - `Needs You` 决策卡默认只展示人话问题与推荐选项按钮，技术关联（PR 链接、变更路径、决策依据）默认折叠；
   - 卡片可一键提交答案、支持失败回退与可关闭提示（dismissible & actionable）；
   - 完整覆盖 `zh` / `en` 双语词条（`web/src/lib/i18n.ts`）与 Light / Dark 主题对比度一致性。

### 6.3 macOS Desktop 与 iOS（`LooperKit`）并行适配契约（RFC 0003）

当 Track A / B / C 服务端 PR 冻结并合入后，严格按 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md) 异步并行派发两个后台子 Agent（零文件重叠）：

#### 冻结服务端契约快照（供 macOS / iOS 子 Agent 直接消费）
- **HTTP 端点**：
  - `POST /api/v1/work_items/list`（入参 `{status?, needs_you_only?, limit?}` → `{items, total, next_cursor}`）
  - `POST /api/v1/work_items/get`（入参 `{item_id, include_events?, include_links?}` → `{item, events, links}`）
  - `POST /api/v1/work_items/answer`（入参 `{item_id, answers, expected_version?, via}` → `{item, event, woke}`）
  - `POST /api/v1/automations/list`、`POST /api/v1/contract_gates/decisions_list`（只读视图）
- **SSE 事件**：
  - `work_item.updated`：`{item_id, status, version, manager_id, title, needs_you_count}`
  - `work_item.needs_you`：`{item_id, title, manager_id, asks_count, needs_you_since}`
  - `automation.run_updated`：`{automation_id, run_id, status, subject_key}`
  - `contract_gate.blocked`：`{package_id, repo, gate_decision, gate_reasons, work_item_id}`
- **向后兼容要求**：
  - 旧版 Looper 服务端返回 `404`（未注册 `/api/v1/work_items/*`）或返回体缺少新字段时，macOS TypeScript 与 iOS Swift `Codable` 模型必须静默降级隐藏 Work Items 入口，绝不崩溃或弹窗报错。

#### 各自所有权与验证门禁
- **macOS Desktop Subagent（分支 `codex/m1-work-items-desktop`，拥有 `desktop/**`）**：
  - 新增 `desktop/src/core/work-items.ts`（+ `.test.ts`），在 `desktop/src/main/sse-client.ts` 与 `desktop/src/core/tray-controller.ts` 接入 `work_item.needs_you` 托盘角标与通知点击跳转；
  - 门禁：`cd desktop && npm run typecheck && npm test && npm run build`。
- **iOS Subagent（分支 `codex/m1-work-items-ios`，拥有 `mobile/ios/**`）**：
  - 新增 `mobile/ios/LooperKit/Sources/LooperKit/Models/WorkItemModels.swift`，扩展 `LooperAPIClient.swift`、`SSEStreamClient.swift`、`LooperStore.swift` 与 `PushNotificationDecisionRouter.swift`（APNs 推送直达 `Needs You` 决策卡）；
  - 门禁：`cd mobile/ios/LooperKit && swift build && swift test`（若修改 `LooperApp/` 则追加 `xcodegen generate` 与 Simulator 构建校验）。

---

## 7. 4 条并行实现轨道精确文件边界表

为确保后续 4 个编码 Worker 可在同一时间窗口并行开发而**零合并冲突**，按以下文件所有权严格切分：

| 轨道 | 分支建议 | 独占新增/修改文件（零重叠） | 禁止触碰范围 |
| --- | --- | --- | --- |
| **Track A**（Work Items + Needs You + Waiting） | `codex/m1-track-a-work-items` | `looper/db/migrations/work_items_and_needs_you.py`<br>`looper/db/work_items.py`<br>`looper/agents/work_items.py`<br>`looper/agents/work_items_validator.py`<br>`looper/agents/work_items_sweeper.py`<br>`looper/agents/v1_domains/work_items.py`<br>`looper/agents/attention.py`（仅去重桥接）<br>`tests/test_work_items_validator.py`<br>`tests/test_work_items_db.py`<br>`changes/m1-track-a-work-items.md` | Track B/C 迁移与领域模块、`web/`、`desktop/`、`mobile/ios/` |
| **Track B**（Automations + `--precheck` + `watch-pr`） | `codex/m1-track-b-automations` | `looper/db/migrations/event_automations_and_watch_pr.py`<br>`looper/db/automations.py`<br>`looper/agents/automations.py`<br>`looper/agents/watch_pr_automation.py`<br>`looper/agents/v1_domains/automations.py`<br>`tests/test_automations_precheck.py`<br>`tests/test_watch_pr_automation_db.py`<br>`changes/m1-track-b-automations.md` | Track A/C 迁移与领域模块、`web/`、`desktop/`、`mobile/ios/` |
| **Track C**（代码级契约门禁） | `codex/m1-track-c-contract-gates` | `looper/db/migrations/contract_gates_and_decision_ledger.py`<br>`looper/db/contract_gates.py`<br>`looper/agents/contract_gates.py`<br>`looper/agents/v1_domains/contract_gates.py`<br>`tests/test_contract_gates.py`<br>`tests/test_contract_gates_db.py`<br>`changes/m1-track-c-contract-gates.md` | Track A/B 迁移与领域模块、`web/`、`desktop/`、`mobile/ios/` |
| **Track D**（Web + 飞书卡片 + 原生双端） | `codex/m1-track-d-web-lark`<br>+ RFC 0003 异步子分支：<br>`codex/m1-work-items-desktop`<br>`codex/m1-work-items-ios` | **Web + 飞书**：<br>`looper/agents/card_actions.py`（新增 `work_item_needs_you`）<br>`web/src/lib/api-work-items.ts`<br>`web/src/components/work-items-drawer.tsx`<br>`web/src/components/needs-you-card.tsx`<br>`web/src/components/automations-panel.tsx`<br>`web/src/components/contract-gates-panel.tsx`<br>`web/src/components/global-attention-pill.tsx`<br>`web/src/pages/work.tsx`<br>`tests/test_work_items_card_actions_db.py`<br>**Desktop**：`desktop/**`<br>**iOS**：`mobile/ios/**` | Track A/B/C DB 与后端核心逻辑 |

### 共享登记文件的防冲突策略（Coordinator 单一整合点）

全仓仅有 3 个轻量登记文件需要跨 Track A/B/C 登记，约定**各 Track 仅按字母序追加本轨道条目**（或由 Coordinator 在集成阶段统一 rebase 合并）：
1. `tests/operation_levels.json`：登记本轨道新增的 `/api/v1/*` `operationId → ActionLevel`；
2. `looper/agents/mobile_auth.py`：在 `_READ_ONLY_DENIED_OPS` 追加本轨道新增的写操作 `operationId`；
3. `looper/agents/serve.py`：仅在 Track A 挂载 `WorkItemWakeSweeper`、Track B 挂载 `AutomationEngine`（通过独立 helper 启动/关闭，避免修改同一代码块）。

---

## 8. 默认关闭基线守卫、受影响冻结快照清单与验证命令

### 8.1 默认关闭开关矩阵

| 开关键（`system_settings`） | 默认值 | 关闭时保证 |
| --- | --- | --- |
| `work_items.enabled` | `false` | 不向 Manager 注入 `looper_work_item_*` 工具、不修改 Manager Prompt、`attention.summary` 不返回 `work_items` section、`WorkItemWakeSweeper` 空转 |
| `automations.enabled` | `false` | 不注入自动化工具、后台轮询空转、不改变既有 `schedules` / `entity_watches` 默认行为 |
| `contract_gates.enabled` | `false` | 既有 `tasks.pr_create` 保持原行为；开启后所有合并与高风险决策强走门禁（未配置仓库默认 `confirm_each`） |

### 8.2 受影响的冻结快照与门禁测试清单

后续 4 条轨道实现 PR 在提交前**必须**核验以下测试与快照文件，不得未经评审修改历史基线：

1. **Prompt 与工具面冻结快照**：
   - `tests/test_session_prompt_snapshots.py`（锁定 `group`/`dm` 路由会话的 Prompt SHA-256 与工具名列表）
   - `tests/fixtures/manager_surfaces_off.json`
   - `tests/fixtures/work_mode_off.json`
   - `tests/fixtures/triage_default_off_tools.json`
2. **API 契约与权限分级门禁**：
   - `tests/operation_levels.json` + `tests/test_tool_levels.py`（校验每个 `/api/v1/*` 与 Manager Tool 的 `ActionLevel`）
   - `tests/test_api_v1_document.py`（校验 OpenAPI 3.1 闭集 Schema 与无重复路由）
   - `tests/test_mobile_auth.py`（校验所有新增写操作均在 `_READ_ONLY_DENIED_OPS`）
3. **数据库迁移与异步编码规范棘轮（Ratchets）**：
   - `tests/test_schema_migration_registry.py`（校验 `apply() -> bool` 签名、order 唯一性、且不破坏 `tests/fixtures/schema_migration_order.json` 历史顺序）
   - `tests/test_asyncio_wait_for_ratchet.py`（严禁使用 `asyncio.wait_for`，必须使用 `asyncio.timeout`）
   - `tests/test_async_file_io_ratchet.py`（严禁在事件循环线程直接做阻塞文件 IO）
   - `tests/test_model_launch_ratchet.py` + `tests/test_model_use_launch_sites.py`（验证零未注册 LLM 调用）
4. **前端与发布门禁**：
   - `tests/test_gate_pagination_browser.py`（Browser stand-in guard）
   - `tests/test_web_source_boundary.py`（前端源码边界）
   - `scripts/ci/check_changelog_fragment.py`（Changelog 片段格式检查）

### 8.3 标准验证命令

```bash
# 1. 核心契约、迁移注册与棘轮测试（无外部 DB 即可运行）
uv run --extra test python -m pytest \
  tests/test_schema_migration_registry.py \
  tests/test_api_v1_document.py \
  tests/test_tool_levels.py \
  tests/test_mobile_auth.py \
  tests/test_session_prompt_snapshots.py \
  tests/test_asyncio_wait_for_ratchet.py \
  tests/test_async_file_io_ratchet.py \
  tests/test_model_launch_ratchet.py \
  tests/test_model_use_launch_sites.py \
  tests/test_web_source_boundary.py

# 2. PostgreSQL 集成测试（指向独立临时库，严禁指向生产库或 ~/.looper）
LOOPER_TEST_DATABASE_URL="postgresql://..." uv run --extra test python -m pytest \
  tests/test_work_items_db.py \
  tests/test_watch_pr_automation_db.py \
  tests/test_contract_gates_db.py \
  tests/test_work_items_card_actions_db.py

# 3. Web 与原生双端验证（Track D）
cd web && npm test && npm run build
cd desktop && npm run typecheck && npm test && npm run build
cd mobile/ios/LooperKit && swift build && swift test
```

---

## 9. 量化验收标准、核心可观测性指标与降级/回滚方案

### 9.1 量化验收标准

| 轨道 | 核心验收指标 | 目标阈值 |
| --- | --- | --- |
| **Track A** | 同一 `(source_kind, source_ref)` 并发写入与通知去重率 | `100%`（数据库唯一索引 + `attention` 去重，零双弹窗） |
| **Track A** | `validate_needs_you_asks()` 对内部 ID/UUID/SHA/本机路径/超长问题的拦截率 | `100%`（单测覆盖 10+ 负例，0 漏过） |
| **Track A** | `Waiting` 项无唤醒源拒绝率 & 到期自动唤醒延迟 | 拒绝率 `100%`；到期唤醒延迟 P95 `<= 90s`（60s 巡检周期） |
| **Track B** | `--precheck` 非 0 退出场景 LLM Token 消耗 | 严格等于 `0` |
| **Track B** | `watch-pr` 并发事件折叠并发度 & 熔断准确性 | 同 `(automation_id, subject_key)` 活跃 run `<= 1`；第 3 次修复尝试 `100%` 熔断转 `Needs You` |
| **Track B** | 非白名单评论阻断率 | `100%`（`denied_sender`，零代码修改执行） |
| **Track C** | `executed_ci_jobs_count == 0` / `security_relevant` / `behaviour_change` / 路径越界自动拦截率 | `100%` 阻断自动合并并转 `Needs You` |
| **Track C** | `basis_kind == 'none'` 自动降档执行率 | `100%`（`decision_ledger.demoted = true`） |
| **Track D** | 飞书卡片点击提交 `work_items.answer` 首响时间 | `<= 2.5s`（`ANSWER_SECONDS` 内返回 toast 并异步更新卡片） |

### 9.2 核心可观测性指标（Structured Logs & Metrics）

- **Track A**：`work_items.created_total{source_kind}`、`work_items.needs_you_validation_rejected_total{code}`、`work_items.waiting_wake_fired_total{source_kind}`、`work_items.answer_wakeup_latency_ms`（P50/P95/P99）。
- **Track B**：`automations.runs_total{kind, status}`（重点关注 `skipped_precheck` 节省比例、`folded` 折叠次数、`circuit_broken` 熔断次数、`denied_sender` 拒绝次数）、`automations.precheck_duration_ms`。
- **Track C**：`contract_gates.merge_evaluations_total{policy, decision, reason}`、`contract_gates.decision_demoted_total{action_class, from_level, to_level}`。
- **Track D**：`card_actions.work_item_press_total{result}`、`web/desktop/ios` SSE 重连与 `work_item.needs_you` 渲染错误率。

### 9.3 降级与回滚方案

1. **零停机一键降级**：将 `system_settings` 中 `work_items.enabled`、`automations.enabled`、`contract_gates.enabled` 任一置为 `false`，立即回退至 v2.15.x 既有行为（`Attention` / `UserGate` / `CompletionLedger` / `Schedules` / `EntityWatch` 全量保留，零数据丢失）。
2. **数据库安全回滚**：3 个迁移均自带幂等 `rollback_ddl`，按逆序 `2860 → 2850 → 2840` 删除新增表即可完全复原，不修改或删除任何 v2.15.x 存量表列。
3. **故障半径隔离**：`WorkItemWakeSweeper`、`AutomationEngine`、飞书卡片回调与 `EntityWatchPoller` 全部包裹有界超时（`asyncio.timeout`）与独立异常隔离，单个外部命令超时或单条记录失败绝不影响主对话与 `looper serve` 进程可用性。
