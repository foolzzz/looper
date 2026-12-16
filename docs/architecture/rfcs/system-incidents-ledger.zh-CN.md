# 系统故障与告警台账（System Incidents Ledger）ERD

## 1. 背景与目标

Looper 在运行过程中会持续执行系统自检与健康探测（运行时登录态、渠道连通性、进程隔离、网关、存储与配置状态等），结果通过 `POST /api/v1/system/status` 的 `checks` 字段暴露。

现状存在两类核心痛点：
1. **顶部横幅噪音过高**：`ClaudeCheckBanner` 在存在多条失败检查时会展开为多行告警墙，持续挤占工作台主视口；用户虽可在本地浏览器隐藏，但缺乏跨会话、可追踪的故障生命周期记录。
2. **故障历史不可观测**：反复抖动的系统/渠道/运行时错误没有结构化台账，难以统计出现次数、首次与最近触发时间、人工确认状态与自动恢复记录。

本方案建设内置的「故障 / 告警台账（System Incidents Ledger）」，目标如下：
- 以 PostgreSQL 表 `system_incidents` 作为单一事实来源，按稳定的去重键（`dedup_key`）对活跃故障去重累计，并在健康检查恢复后自动归档恢复。
- 提供类型化 `/api/v1/incidents/*` 接口，支持查询、摘要统计、人工确认（`acknowledge`）与人工恢复（`resolve`）。
- 在工作台顶部新增「故障（Incidents）」视图（`#work/view/incidents`）及活跃故障计数角标。
- 将顶部 `ClaudeCheckBanner` 瘦身为严格单行紧凑提示栏，仅展示核心摘要、活跃故障数、一键跳转台账入口与收起/展开控制。

## 2. 数据库表结构与迁移策略

### 2.1 表定义（`system_incidents`）

表结构同时写入 `looper/db/schema.sql`（新库初始化）与独立迁移模块 `looper/db/migrations/system_incidents.py`（`order = pending_order = 2750`，兼容存量数据库平滑升级）：

```sql
CREATE TABLE IF NOT EXISTS system_incidents (
    incident_id      TEXT PRIMARY KEY,
    dedup_key        TEXT NOT NULL,
    source           TEXT NOT NULL,
    component        TEXT NOT NULL,
    severity         TEXT NOT NULL
                     CHECK (severity IN ('info', 'warn', 'error', 'critical')),
    state            TEXT NOT NULL DEFAULT 'open'
                     CHECK (state IN ('open', 'acknowledged', 'resolved')),
    summary          TEXT NOT NULL,
    detail_json      TEXT NOT NULL DEFAULT '{}',
    remediation      TEXT NOT NULL DEFAULT '',
    occurrences      INTEGER NOT NULL DEFAULT 1
                     CHECK (occurrences >= 1),
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    acknowledged_at  TIMESTAMPTZ,
    acknowledged_by  TEXT,
    resolved_at      TIMESTAMPTZ,
    resolution_note  TEXT
);
```

### 2.2 索引设计

| 索引名 | 定义 | 用途 |
| --- | --- | --- |
| `idx_system_incidents_active_dedup` | `UNIQUE (dedup_key) WHERE state <> 'resolved'` | 保证同一 `dedup_key` 至多存在一条活跃（`open`/`acknowledged`）记录，实现幂等 upsert；已恢复历史行互不冲突 |
| `idx_system_incidents_state_last_seen` | `(state, last_seen_at DESC)` | 按状态过滤与按最近触发时间倒序分页 |
| `idx_system_incidents_source_active` | `(source, dedup_key) WHERE state <> 'resolved'` | 对账时按 `source` 快速扫描需自动恢复的活跃记录 |
| `idx_system_incidents_component_last_seen` | `(component, last_seen_at DESC)` | 按组件过滤与排障检索 |

### 2.3 仓储接口（`looper/db/system_incidents.py`）

纯数据层（不导入 `looper.agents`）：
- `record_or_bump_incident(...)`：按活跃 `dedup_key` 幂等插入或累加 `occurrences + 1`，刷新 `last_seen_at`、`severity`、`summary`、`detail_json`、`remediation`；保持 `first_seen_at`、`incident_id` 与已有的 `acknowledged` 状态不变。
- `auto_resolve_missing_incidents(source, active_dedup_keys, resolution_note=...)`：将指定 `source` 下不在 `active_dedup_keys` 集合中的活跃故障置为 `resolved`，写入 `resolved_at` 与 `resolution_note`。
- `list_incidents(state=None, component=None, limit=100)`：强制上限 `1 <= limit <= 200`；支持 `state` 为 `open` / `acknowledged` / `resolved` / `active`（含 `open` 与 `acknowledged`）；排序遵循活跃优先（`open` → `acknowledged` → `resolved`），组内按 `last_seen_at DESC, incident_id DESC`。
- `summarize_incidents()`：返回 `open`、`acknowledged`、`resolved`、`active` 计数以及最新一条活跃故障摘要 `latest_active`。
- `acknowledge_incident(incident_id, actor=...)`：将 `open` 故障标记为 `acknowledged`（对已 `acknowledged` 幂等返回；若已 `resolved` 返回冲突错误；不存在返回 `None`）。
- `resolve_incident(incident_id, note=...)`：将活跃故障标记为 `resolved`（对已 `resolved` 幂等返回；不存在返回 `None`）。

## 3. 生命周期与实时对账（Reconciler）

```text
  [健康检查异常 fail/warn]
             │
             ▼
          (open) ──── 再次命中同一 dedup_key ───▶ occurrences += 1, 更新 last_seen_at
           │  │
  人工确认  │  └──────── 检查恢复健康 / 人工解决 ────────┐
           ▼                                           ▼
     (acknowledged) ──── 再次命中仍保持 acknowledged ──▶ (resolved)
           │                                           ▲
           └─────────── 检查恢复健康 / 人工解决 ────────┘
```

### 3.1 去重键与严重度映射（`looper/agents/incident_recorder.py`）

- 稳定去重键格式：`f"{source}:{component}:{code_or_kind}"`（默认 `source = "status_checks"`）。
  - 对于带冒号复合 ID 的检查（如 `channel_down:<channel_id>`），拆分为 `component = <channel_id>`、`code_or_kind = "channel_down"`。
  - 对于普通检查（如 `claude_login`、`process_confinement`、`gateway`），`component = check.id`、`code_or_kind = check.status`。
- 严重度映射：
  - `database` / `process_confinement` 的 `fail` → `critical`
  - 其他 `fail` → `error`
  - `warn` → `warn`
  - `ok` / `skip` 不写入故障。
- **防误消警保护**：处于 `pending` 状态的检查（启动探针尚未完成）不视为故障，同时其关联的 `component` 也不参与本轮 `auto_resolve_missing_incidents`，避免启动瞬间将未恢复故障错误标为已恢复。
- **敏感信息脱敏**：写入 `summary`、`detail_json`、`remediation` 前统一经 `redact_diagnostic` 处理。

### 3.2 非阻塞与接入点

- 在 `looper/agents/v1_domains/status.py` 执行 `system.status` 返回前调用 `reconcile_status_checks(checks)`。
- 对账内部使用 `asyncio.timeout(...)` 限定超时，并捕获数据库连接池未初始化、fenced、只读降级（`ReadOnlySQLTransactionError`）或任意数据库异常，仅记录日志，绝不阻塞或导致 `system.status` 失败。
- 严格禁止在 `async def` 中执行同步文件 I/O（符合 `tests/test_async_file_io_ratchet.py`）。

## 4. API 契约（`/api/v1/incidents/*`）

模块路径：`looper/agents/v1_domains/incidents.py`（自动发现注册，所有操作登记于 `tests/operation_levels.json`，等级均为 `inside`）。

| Operation ID | Method & Path | Risk | 请求参数（closed schema） | 响应主体 |
| --- | --- | --- | --- | --- |
| `incidents.list` | `POST /api/v1/incidents/list` | `read` | `{state?: "open"\|"acknowledged"\|"resolved"\|"active", component?: string, limit?: int(1..200)}` | `{incidents: Incident[], summary: IncidentSummary}` |
| `incidents.summary` | `POST /api/v1/incidents/summary` | `read` | `{}` | `{open, acknowledged, resolved, active, latest_active}` |
| `incidents.acknowledge` | `POST /api/v1/incidents/acknowledge` | `write` | `{incident_id: string, actor?: string}` | `{incident: Incident}` |
| `incidents.resolve` | `POST /api/v1/incidents/resolve` | `write` | `{incident_id: string, note?: string}` | `{incident: Incident}` |

错误码约定：
- 未知 `incident_id` → `ErrorCode.NOT_FOUND` (404)
- 对已 `resolved` 的故障执行 `acknowledge` → `ErrorCode.CONFLICT` (409)
- 非法过滤参数 / 超界 `limit` → `ErrorCode.INVALID` (400)
- 数据库不可用 → `ErrorCode.UNAVAILABLE` (503)

## 5. 前端交互与视觉设计

遵循 `docs/design.md` 的 `@theme` 令牌、`components/ui` 复用及 WCAG AA / 触控尺寸 / 响应式规范：

1. **API 客户端（`web/src/lib/api-incidents.ts`）**：封装 `listIncidents`、`fetchIncidentSummary`、`acknowledgeIncident`、`resolveIncident` 及完整 TypeScript 类型。
2. **故障台账页（`web/src/pages/incidents.tsx`）**：
   - 顶部提供状态筛选（全部 / 进行中 / 已确认 / 已恢复）与手动刷新按钮，并展示各状态计数摘要。
   - 列表项展示：严重度徽标（`critical`/`error`/`warn`/`info`）、状态徽标（进行中/已确认/已恢复）、组件与来源、摘要文案、出现次数（`occurrences`）、首次/最近出现时间。
   - 支持展开查看结构化原始详情（`detail_json`）与修复建议（`remediation`）、确认人及恢复备注。
   - 提供行内「确认（Acknowledge）」与「标记恢复（Resolve）」按钮，操作后就地刷新列表与计数。
   - 完整中英文双语文案（`useWorkLocale()`）。
3. **工作台注册（`web/src/lib/work.ts`、`web/src/pages/work.tsx`、`web/src/App.tsx`）**：
   - `WorkEmbeddedViewPage` 增加 `"incidents"`，支持 `#work/view/incidents` 与 `#incidents` 路由。
   - `WorkTopTabs` 新增「故障 / Incidents」Tab，轮询 `/api/v1/incidents/summary` 并显示活跃故障（`active = open + acknowledged`）徽标计数。
4. **单行紧凑顶部告警栏（`web/src/components/claude-check-banner.tsx`）**：
   - 无论当前有 1 条还是多条失败检查，顶部横幅均收束为**严格单行**紧凑条（`truncate` 截断，禁止多行堆叠）。
   - 展示：告警图标 + 精简主标题（首条失败项摘要）+ 活跃计数徽标（如 `共 N 项`）+ 直达 `#work/view/incidents` 的「查看台账 / View ledger」链接按钮 + 收起/展开控制（沿用 `localStorage` 指纹记忆，状态或详情变化时自动重新浮出）。

## 6. 边界条件与异常兜底

- **数据库降级/未初始化**：对账器静默跳过并打日志；前端接口返回 503 时台账页展示友好错误与重试按钮，工作台 Tab 角标静默降级不报错。
- **高并发重复写入**：依靠 PostgreSQL 部分唯一索引 `idx_system_incidents_active_dedup` 与 `ON CONFLICT ... DO UPDATE` 保证并发写入安全无重复活跃行。
- **列表上限保护**：前后端与 DB 层均强制 `limit <= 200`，防止历史故障表膨胀拖垮页面。
- **无硬编码模型名与无隐私泄露**：不引用具体模型/供应商硬编码名称，脱敏后再落库。

## 7. 验收与测试计划

- **后端单测（`tests/test_system_incidents.py`）**：
  - `schema.sql` 与迁移 `2750` 完整性检查（含 `fresh_ddl`、`pending`、`apply` 返回 `bool`）。
  - 仓储层 `record_or_bump_incident` 幂等累加、`auto_resolve_missing_incidents` 自动恢复、`list_incidents` 排序/过滤/200 上限、`summarize_incidents`、`acknowledge_incident` 与 `resolve_incident` 状态机流转。
  - `incident_recorder` 对账逻辑（`fail`/`warn`/`pending`/`ok`、复合 check id 拆分、脱敏、DB 异常非阻塞降级、超时使用 `asyncio.timeout`）。
  - `/api/v1/incidents/*` 路由 schema 校验、`operation_levels.json` 注册一致、与 `system.status` 集成对账。
- **仓库守卫测试**：`tests/test_async_file_io_ratchet.py`、`tests/test_web_source_boundary.py`、`tests/test_tool_levels.py`、`tests/test_v1_domain_discovery.py`、`tests/test_api_v1_document.py`、`tests/test_schema_migration_registry.py`。
- **前端单测（Vitest）**：
  - `web/src/pages/incidents.test.tsx`：筛选、展开详情与修复建议、Acknowledge/Resolve 交互、空态/错误态、中英文切换。
  - `web/src/components/claude-check-banner.test.tsx`：单行紧凑渲染（多条失败仍为单行）、计数与 `#work/view/incidents` 跳转链接、脱敏、收起/恢复与详情变更重现。
  - `web/src/App.test.tsx`：工作台「故障」Tab 渲染、徽标计数与 `#work/view/incidents` 路由切换。
- **前端构建**：`npm --prefix web test` 与 `npm --prefix web run build` 全绿。
