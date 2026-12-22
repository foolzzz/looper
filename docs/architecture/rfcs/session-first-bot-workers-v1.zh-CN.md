# ERD: Session 一等公民化、可变 `session.project_id` 与 Bot 统管递归 Worker 架构 (v1)

- **状态**: Approved（已定稿，进入实施）
- **作者**: Looper Engineering
- **创建日期**: 2026-12-21
- **风险等级**: Tier L3（数据库增量在线演进 + Always-Resumable 会话续接引擎 + 工作台双视角主交互升级）
- **前置架构**: `docs/architecture/rfcs/bot-coordinator-and-dynamic-workers-v1.zh-CN.md`（Bot 协调者 + 动态 Worker + Connectors 两层心智收敛）

---

## 1. 背景与目标

### 1.1 现存架构痛点

Looper 早期将顶层工作单元抽象为批处理工单式的 **`Task`**，导致在真实研发与运维协同中出现三类结构性摩擦：

1. **批处理死终态过重（One-shot Ticket Semantics）**：
   - 现有 `Task` 状态机为 `init (ready) → pending → assigned → running → completed / failed / stopped / cancelled`。
   - 创建前需要 `Draft → Start` 仪式；一旦进入 `completed / failed / stopped`，协调进程被销毁、临时 worktree 被清理，底部输入框锁死无法继续追问或补充上下文，违背真实工程“多轮讨论 → 验证 → 追加修改 → 再次复盘”的持续演进规律。
2. **「Bot 会话」与「Project 任务」双轨割裂**：
   - 工作台左栏上半部分是轻量、可 `--resume` 的 Bot 对话（`manager_sessions`），但不直接挂载工作目录/Diff/子 Worker 树；下半部分是挂载了 Worktree/Diff/Worker 的 `tasks`，却套着沉重的单次结单外壳。
3. **Worker 被错误绑定在单一 Project / Task 下**：
   - 现实中 **Worker 属于 Bot，不属于 Project**——同一个 Bot 在一次排查或需求会话中，经常需要跨多个 Project 仓库协同（例如一个 Worker 排查网关仓、另一个 Worker 修改后端服务仓并补前端页面，甚至同一个 Worker 读取多个仓库上下文）。
   - `Project` 本质上是对**工作内容与代码仓资产的划分**（仓库目录、知识文档、项目 Skill、定时触发与成本归集），不应成为锁死 Session 或 Worker 归属权的父级容器。

### 1.2 核心目标

1. **用 `Session` 全面替代 `Task` 作为用户侧一等工作单元**：
   - 用户操作路径收敛为：**选择聊天对象（默认 `秘书` 或任意领域 `Bot`）→ 选择已有 `Session` 继续推进，或点击 `+ New Session` 立即开聊**。
   - **去死终态（Always-Resumable）**：单轮执行结束后 Session 从 `working` 回到 `idle`（失败则记录 `last_error`），输入框永远可用；随时发送补充信息自动恢复激活并 `--resume` 原会话上下文。只有显式 `Archive`（或后台定时会话闲置超期自动归档）才会收起并回收工作现场。
2. **`project_id` 作为 `Session` 的直接可空、可更新属性**：
   - `New Session` 创建时 `project_id` 默认可为 `NULL`（零前置填单负担）；
   - 后续无论是用户在会话顶栏手动指定/切换/清空项目、外部渠道配置改绑，还是发现分错项目重新归类，直接更新 `manager_sessions.project_id` 即可立即生效，无多对多中间表脏残留；
   - 当且仅当 `session.project_id IS NULL` 且 Bot 或其子 Worker 首次进入已注册 Project 目录时，自动补全 `session.project_id`（永不覆盖已显式配置的值）。
3. **确立 `Bot → Bot Session → 递归 Worker Session` 所有权树**：
   - `Worker Session` 唯一归属 `<bot_id, session_key>`，不归属 `Project`；每个 `Worker Session` 自带独立可空的 `project_id` 与 `work_dir`（默认继承根会话，跨仓时记录各自命中的项目）；
   - 支持任意节点继续派生下级子 `Worker / Explorer Session`（硬上限 `MAX_WORKER_TREE_DEPTH = 4`），界面可**递归展开**任意层级并直连任意节点对话或查看完整执行轨迹。
4. **存量数据与外部接口 100% 零停机兼容**：
   - 存量 `tasks` 行在线幂等映射为所属 Bot 名下的 `manager_sessions` 行（继承原 `project_id`）；保留 `/api/v1/tasks/*` 与 `loopercli task-*` 兼容 Facade，不中断既有定时任务、Webhook、外部告警脚本与历史账单。

---

## 2. 核心领域模型与不变量

### 2.1 四大核心实体与关系图

```mermaid
erDiagram
    BOT ||--o{ BOT_SESSION : owns
    BOT_SESSION ||--o{ WORKER_SESSION : spawns_root
    WORKER_SESSION ||--o{ WORKER_SESSION : spawns_child
    PROJECT ||--o{ BOT_SESSION : primary_project_id
    PROJECT ||--o{ WORKER_SESSION : worker_project_id
```

| 实体 | 底层载体 | 主键 / 归属 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **Bot（协调者）** | `managers` | `id`（内置 `'manager'` 显示为 **`秘书` / `Secretary`**；领域 Bot 为 `manager-<slug>`） | 长期人格、SOUL 提示词、工具权限、连接器（Lark/Telegram）与动态 Worker 池的唯一所有者。 |
| **Bot Session（根会话）** | `manager_sessions` | `(manager_id, session_key)`；直接携带可空、可更新的 `project_id` 属性 | 用户/群聊/定时触发与某个 Bot 围绕一件事展开的持久化对话单元；始终可续聊（Always-Resumable）。 |
| **Worker Session（执行子会话）** | `live_worker_dispatches`（联合投影历史 `agent_spawns`） | `id`（`dispatch_id`），归属 `(manager_id, coordinator_session_key)` 与可选 `parent_dispatch_id` | Bot（或上级 Worker）动态拉起的隔离执行/评审会话；自带独立 `work_dir` / `worktree` 与可选 `project_id`，不归属 Project，支持递归嵌套（Depth `1..4`）。 |
| **Project（工作内容与仓库资产）** | `projects` | `project_id` | 代码仓默认目录、知识文档（`project_documents`）、项目 Skill、定时策略及跨 Bot 工作记录聚合视角。 |

### 2.2 关键状态机与不变量

1. **Session 生命周期 vs 运行态分离**：
   - **持久化生命周期（`lifecycle_state`）**：仅两态——`active`（活跃可见）与 `archived`（已归档收纳）。任何处于 `archived` 的会话一旦收到新用户消息，**原子自动切回 `active`** 并续跑。
   - **实时运行态（`runtime_state`，由活跃运行与门禁实时派生）**：
     - `needs_you`：存在未关闭的用户门禁（`task_user_gates.status = 'open'`）或待确认操作。
     - `working`：根 Bot Session 当前有运行中的 turn，或其递归树下任意 `Worker Session` 处于 `starting | working | stopping`。
     - `idle`：无运行中进程且无未决门禁；若上一轮异常终止，附带非空 `last_error` 用于红点提示，但**绝不禁用输入或锁死会话**。
2. **可变 `session.project_id` 与跨 Project 聚合不变量**：
   - `manager_sessions.project_id` 为可空外键（`REFERENCES projects(id) ON DELETE SET NULL`），可在任意时刻通过 `sessions.update` 绑定、改绑或清空（设为 `NULL`）。
   - 仅当 `manager_sessions.project_id IS NULL` 时，Bot 或子 Worker 命中已注册 Project 目录后才自动补全该列，绝不覆盖用户或配置显式指定的 `project_id`。
   - 当按某 `project_id` 查看工作记录（`Projects` 视角与 `projects.work_summary`）时，查询命中条件为：
     `s.project_id = :pid OR EXISTS (SELECT 1 FROM live_worker_dispatches w WHERE w.manager_id = s.manager_id AND w.coordinator_session_key = s.session_key AND w.project_id = :pid)`，主归属与跨仓子 Worker 涉及均清晰可见，且零中间表同步成本。
3. **Worker 归属与递归树不变量**：
   - 每个 `Worker Session` 必须归属明确的 `(manager_id, coordinator_session_key)`；`task_id` 与 `project_id` 均为可选属性。
   - 递归深度 `tree_depth` 严格约束为 `1 <= tree_depth <= 4`（Depth 0 为根 `Bot Session`）；当 `parent_dispatch_id IS NULL` 时 `tree_depth = 1`，否则 `tree_depth = parent.tree_depth + 1`，且要求子节点的 `(manager_id, coordinator_session_key)` 与父节点严格一致。
4. **Worktree 生命周期对齐 Session 归档**：
   - 单轮 Turn 完成或 Worker 释放（`idle / released`）时**不再默认删除 Worktree**，保留代码现场供用户继续 Diff Review 与多轮追加修改。
   - 仅当根 Session 执行 `Archive`（且满足“无未提交改动”或用户显式确认清理）时，触发关联 Worktree 回收。

---

## 3. 数据库 Schema 与在线迁移设计

沿用 Looper 的 PostgreSQL 在线无锁迁移规范（`looper/db/migrations/session_first_bot_workers.py`，`order = 2780`，`NOT VALID` → `OnlineStep` 后台 `VALIDATE CONSTRAINT`），所有变更向后兼容现有 28 张外键关联 `tasks(id)` 的子表。

### 3.1 扩展 `manager_sessions`（一等公民 Session 与可变 `project_id`）

```sql
-- 1. 扩展 kind 枚举（新增 'workspace'，与存量 'operator' / 'task' / 'group' / 'dm' / 'client' 共存）
-- 通过 _widen_check.ddl("manager_sessions", "kind", "manager_sessions_kind_check", ("workspace",)) 在线扩宽

-- 2. 新增一等公民工作属性与可变 project_id 列
ALTER TABLE manager_sessions
    ADD COLUMN IF NOT EXISTS title                      TEXT,
    ADD COLUMN IF NOT EXISTS project_id                 TEXT REFERENCES projects(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS lifecycle_state            TEXT NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS archived_at                TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS auto_archive_idle_seconds  INTEGER,
    ADD COLUMN IF NOT EXISTS primary_work_dir           TEXT,
    ADD COLUMN IF NOT EXISTS worktree_path              TEXT,
    ADD COLUMN IF NOT EXISTS worktree_branch            TEXT,
    ADD COLUMN IF NOT EXISTS last_error                 TEXT,
    ADD COLUMN IF NOT EXISTS legacy_task_id             TEXT REFERENCES tasks(id) ON DELETE SET NULL;

-- 约束（先 NOT VALID，在线步骤 VALIDATE）
ALTER TABLE manager_sessions
    ADD CONSTRAINT manager_sessions_lifecycle_state_check
    CHECK (lifecycle_state IN ('active', 'archived')) NOT VALID;

ALTER TABLE manager_sessions
    ADD CONSTRAINT manager_sessions_auto_archive_check
    CHECK (auto_archive_idle_seconds IS NULL OR auto_archive_idle_seconds >= 60) NOT VALID;

-- 索引：支持按 Bot / 按 Project / 按历史 Task 毫秒级寻址与自动归档巡检
CREATE UNIQUE INDEX IF NOT EXISTS idx_manager_sessions_legacy_task
    ON manager_sessions (legacy_task_id)
    WHERE legacy_task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_manager_sessions_bot_lifecycle
    ON manager_sessions (manager_id, lifecycle_state, last_active_at DESC);

CREATE INDEX IF NOT EXISTS idx_manager_sessions_project
    ON manager_sessions (project_id, lifecycle_state, last_active_at DESC)
    WHERE project_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_manager_sessions_auto_archive
    ON manager_sessions (last_active_at)
    WHERE lifecycle_state = 'active' AND auto_archive_idle_seconds IS NOT NULL;
```

### 3.2 扩展 `live_worker_dispatches`（归属 Bot Session + 递归树）

```sql
ALTER TABLE live_worker_dispatches
    ADD COLUMN IF NOT EXISTS parent_dispatch_id TEXT REFERENCES live_worker_dispatches(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS tree_depth         INTEGER NOT NULL DEFAULT 1;

ALTER TABLE live_worker_dispatches
    ADD CONSTRAINT live_worker_dispatches_tree_depth_check
    CHECK (tree_depth BETWEEN 1 AND 4) NOT VALID;

-- 拓宽 dispatch_kind 以原生支持 'session'（彻底解除对 task_id 的硬依赖）
-- dispatch_kind IN ('task', 'session', 'direct_chat')
-- live_worker_dispatches_kind_task_check 演进为：
--   (dispatch_kind = 'task' AND task_id IS NOT NULL)
--   OR (dispatch_kind = 'session' AND coordinator_session_key IS NOT NULL)
--   OR (dispatch_kind = 'direct_chat' AND task_id IS NULL)

CREATE UNIQUE INDEX IF NOT EXISTS idx_live_worker_session_active_seat
    ON live_worker_dispatches (manager_id, coordinator_session_key, seat_key)
    WHERE dispatch_kind = 'session'
      AND coordinator_session_key IS NOT NULL
      AND state IN ('starting', 'working', 'idle', 'stopping');

CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_bot_session
    ON live_worker_dispatches (manager_id, coordinator_session_key, created_at ASC)
    WHERE coordinator_session_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_parent
    ON live_worker_dispatches (parent_dispatch_id, created_at ASC)
    WHERE parent_dispatch_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_live_worker_dispatches_project
    ON live_worker_dispatches (project_id, updated_at DESC)
    WHERE project_id IS NOT NULL;
```

### 3.3 递归查询（带循环保护与深度上限）

```sql
WITH RECURSIVE worker_tree AS (
    SELECT
        d.id, d.parent_dispatch_id, d.manager_id, d.coordinator_session_key,
        d.seat_key, d.role_kind, d.title, d.state, d.work_dir, d.project_id,
        d.tree_depth, d.turn_count, d.cost_usd, d.last_summary, d.updated_at,
        ARRAY[d.id] AS path
    FROM live_worker_dispatches d
    WHERE (d.manager_id = $1 AND d.coordinator_session_key = $2)
       OR ($3::text IS NOT NULL AND d.task_id = $3)
    AND d.parent_dispatch_id IS NULL

    UNION ALL

    SELECT
        c.id, c.parent_dispatch_id, c.manager_id, c.coordinator_session_key,
        c.seat_key, c.role_kind, c.title, c.state, c.work_dir, c.project_id,
        c.tree_depth, c.turn_count, c.cost_usd, c.last_summary, c.updated_at,
        t.path || c.id
    FROM live_worker_dispatches c
    JOIN worker_tree t ON c.parent_dispatch_id = t.id
    WHERE NOT (c.id = ANY(t.path))
      AND array_length(t.path, 1) < 4
)
SELECT * FROM worker_tree
ORDER BY tree_depth ASC, updated_at DESC;
```

---

## 4. 接口契约与兼容层设计

所有新接口遵循 Looper `/api/v1` 统一 POST JSON 规范，注册至 `tests/operation_levels.json` 与 OpenAPI schema，并保持 `closed=True` 参数校验。

### 4.1 一等公民 Session API（`/api/v1/sessions/*`）

| 端点 | Operation ID | 职责与核心参数 | 关键返回字段 / 错误码 |
| :--- | :--- | :--- | :--- |
| `POST /api/v1/sessions/list` | `sessions.list` | 按 `bot_id?`、`project_id?`（含 `include_worker_projects`）、`lifecycle_state?`（`active \| archived \| all`）、`runtime_state?`、`query?`、`cursor?`、`limit?` 分页列出 Sessions。 | `items[]`（含 `bot_id`, `bot_name`, `session_key`, `chat_session_id`, `title`, `channel`, `project_id`, `project_name`, `worker_project_ids[]`, `lifecycle_state`, `runtime_state`, `last_error`, `active_worker_count`, `total_worker_count`, `waiting_gates`, `legacy_task_id`, `last_active_at`），`next_cursor`。 |
| `POST /api/v1/sessions/create` | `sessions.create` | 为指定 `bot_id`（默认 `'manager'`）新建 Session：`title?`, `project_id?`（可为 `null`）, `work_dir?`, `initial_message?`。若提供 `initial_message`，原子创建并立即发起首轮运行（零 `Draft → Start` 仪式）。 | `{ session, correlation_id }`；`404`（Bot 或 Project 不存在）、`400`（非法路径）。 |
| `POST /api/v1/sessions/get` | `sessions.get` | 按 `(bot_id, session_key)`、`session_id` 或 `legacy_task_id` 读取会话完整元数据、关联 `project_id`、活跃 Worktree 与未决门禁。 | `{ session }`；`404` 未找到。 |
| `POST /api/v1/sessions/update` | `sessions.update` | 原地更新会话属性：`title?`, `project_id?`（传 string 绑定/切换，传 `null` 清空）, `primary_work_dir?`, `auto_archive_idle_seconds?`；若绑定了 `legacy_task_id` 且新 `project_id` 非空，同事务同步 `tasks.project_id`。 | `{ session }`；`404`（Session 或 Project 不存在）。 |
| `POST /api/v1/sessions/tree` | `sessions.tree` | 懒加载指定 `<bot_id, session_key>` 的**完整递归会话树**（Root `Bot Session` + 嵌套 `children[]` 递归 `Worker Sessions` + 合并历史 `agent_spawns` 只读节点）。 | `{ root, total_workers, active_workers, max_depth_reached }`。 |
| `POST /api/v1/sessions/send` | `sessions.send` | 统一 Always-Resumable 发消息入口：`bot_id`, `session_key`（或 `legacy_task_id`）, `text`, `target_dispatch_id?`, `delivery?`。若处于 `archived` / `idle` / 历史完结态，自动恢复激活并执行 `--resume` 或 Planner→Bot 上下文桥接。 | `{ correlation_id, session_id, target_kind, auto_restored, handoff_mode }`；`409`（目标 Worker 正在强停止中）。 |
| `POST /api/v1/sessions/archive` | `sessions.archive` | 归档 `<bot_id, session_key>`：检查关联 Worktree 脏状态（`force=false` 返回 `409 dirty_worktree`）；自底向上停止活跃子 Worker；清理 Worktree 并写 `lifecycle_state = 'archived'`。 | `{ archived: true, stopped_workers, cleaned_worktrees, session }`；`409`（脏工作区需确认）。 |
| `POST /api/v1/sessions/restore` | `sessions.restore` | 将已归档 Session 恢复至 `lifecycle_state = 'active'`。 | `{ restored: true, session }`。 |
| `POST /api/v1/sessions/spawn_workers` | `sessions.spawn_workers` | 直接在 `<bot_id, session_key>` 下拉起 1..N 个 `Worker Sessions`（无需 `task_id`），支持 `parent_dispatch_id`（Depth 1..4 递归）与每 Worker 独立的 `work_dir` / `project_id`。 | `{ bot_id, session_key, workers[] }`；`400`（超最大深度 4）。 |
| `POST /api/v1/projects/work_summary` | `projects.work_summary` | 基于 `manager_sessions.project_id` 与子 Worker `live_worker_dispatches.project_id` 聚合某 Project 跨所有 Bot 的工作视图。 | `{ project, counts, bots_breakdown[], active_worktrees[], sessions[] }`。 |

### 4.2 存量 `/api/v1/tasks/*` 与 `loopercli` 兼容 Facade

1. **写入路径双写同步**：`tasks/create`、`tasks/start`、`tasks/archive`、`tasks/unarchive` 与 `loopercli task-create` 保持原签名不变，在写入 `tasks` 时同步维护对应 `manager_sessions` 行（`legacy_task_id = task_id`, `project_id = tasks.project_id`）。
2. **后台定时/Webhook 自动归档**：定时任务与 Webhook 创建的后台会话默认设置 `auto_archive_idle_seconds = 86400`（24h 静默无人工发言后自动归档）；操作者一旦手动发言，立即清空 `auto_archive_idle_seconds = NULL`。
3. **路由兼容**：旧链接 `#work/task/<task_id>` 无缝解析到对应会话，不产生 404 或断链。

---

## 5. 存量数据幂等迁移与历史任务 Resume 桥接

### 5.1 存量 `tasks` 在线幂等回填策略

按主键分段（`LIMIT 500`）幂等执行 `backfill_legacy_tasks()`，把存量 `tasks` 全部映射到所属 Bot 名下的 `manager_sessions`：
- `manager_id = COALESCE(tasks.manager_id, 'manager')`
- `session_key = COALESCE(NULLIF(tasks.coordinator_session_key, ''), 'task:web:' || tasks.id)`
- `project_id = tasks.project_id`（可空、后续可随时更改）
- **生命周期分流**：
  - `pending / assigned / running / waiting_user / awaiting_budget / init / draft` → `active`
  - `failed / stopped`（7 天内）→ `active`（写 `last_error = tasks.error`）
  - `completed / cancelled`（3 天内且未手动归档）→ `active`
  - 其余远期历史记录或已在 `task_archives` 中 → `archived`（折叠进已归档抽屉）

### 5.2 历史已结束任务点开即续聊（Seamless Resume & Handoff）

```mermaid
flowchart TD
    U[用户向 Session 发新消息] --> R{lifecycle_state == archived?}
    R -- 是 --> A[自动恢复 active 并清空 auto_archive]
    R -- 否 --> M
    A --> M{会话类型与状态?}
    M -- 纯 Bot Session / employee 模式 --> E[检查原 work_dir / worktree 可达性]
    E -- 存在 --> RES[执行 --resume 唤醒原 Bot 会话]
    E -- 已清理 --> REC[回退仓库默认目录 + 注入状态提示] --> RES
    M -- 历史已结束 planner 流水线 --> H[组装 Handoff Brief: 原需求 + result_summary / error + 目录]
    H --> NEW[升级为 Bot 协调会话并由所属 Bot 接管续聊, 旧步骤保留为折叠历史]
```

---

## 6. 前端双视角与递归会话树交互设计 + 边界兜底

1. **左栏 `Bots ⇄ Projects` 二段切换器**：
   - **`Bots` 视角（默认）**：先选 `秘书` 或领域 `Bot` → 展示该 Bot 名下 Sessions（带 `#Project` 胶囊、可选 `#Project` 筛选、一键 `+ New Session`、可递归展开的 Depth 1..4 `SessionTree`）+ 底部折叠「已归档」。
   - **`Projects` 视角**：列出所有 Project → 展开某 Project 跨所有 Bot 聚合查看相关 Sessions（展示负责 Bot 徽标、`主归属 / 子 Worker 涉及` 标识、同样支持递归展开子 Worker 树并一键直聊），并提供 `+ 在此项目新建会话` 与 `项目主页` 入口。
2. **会话顶栏内联 `Project` 属性选择器**：随时点击设置、切换或清空当前 `session.project_id`（调用 `sessions.update`）。
3. **永不锁死的 Always-Resumable 输入框**：任意已结束/已停止/已归档会话底部输入框保持可用，发消息通过 `sessions.send` 自动唤醒续聊。
4. **可靠性与边界兜底**：
   - 递归深度硬上限 `tree_depth <= 4` + SQL `CYCLE` 路径数组防死循环；
   - 归档/停止父节点按 `tree_depth DESC` 自底向上级联停止后代子 Worker，杜绝孤儿进程；
   - `os.path.realpath` 最长前缀匹配（带路径分隔符边界），防 `/repo` 误命中 `/repo-v2`；
   - `sessions.archive` 默认校验脏 Worktree（返回 `409 dirty_worktree`），防止误删未提交代码。

---

## 7. 分阶段交付、验收与可观测性

1. **Wave 1（数据层与 API）**：在线迁移 `2780`、`looper/db/bot_sessions.py`、递归 `live_workers`、`/api/v1/sessions/*` 与 `projects.work_summary`、存量回填与 OpenAPI/冻结门禁测试。
2. **Wave 2（运行时续接与回收）**：Always-Resumable `sessions.send`（自动恢复 + Planner→Bot Handoff）、脏 Worktree 归档门禁与 `auto_archive_idle_seconds` 后台巡检。
3. **Wave 3（工作台前端与 UX 评审）**：`Bots ⇄ Projects` 左栏双视角、递归 `SessionTree` 组件、会话顶栏内联 `Project` 选择器、`ProjectPage` 跨 Bot 聚合主页、Vitest + `tsc -b && vite build` + Independent UX Evaluator 门禁。
4. **可观测性指标与告警**：
   - 指标：`looper_session_resume_total{mode,outcome}`、`looper_worker_tree_depth_histogram`、`looper_worker_depth_rejected_total`、`looper_session_archive_total{trigger,worktree_action}`、`looper_worktree_orphan_gauge`；
   - 告警：`SessionResumeErrorRate > 5%`（P1）、`OrphanWorktreeCount > 20`（P2）、`WorkerDepthRejectedSpike > 10/h`（P2）。
