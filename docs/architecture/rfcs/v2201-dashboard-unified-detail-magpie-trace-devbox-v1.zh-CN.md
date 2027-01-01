# ERD：Looper `v2.20.1` — 统一任务详情页、Linear 风格任务进度看板、Magpie 风格原始 LLM Trace 检查器、移动端同步（RFC 0003）与透明远程 Devbox UI 闭环

- **状态**：已拍板待实施（Tier L3 — 含 DB Migration `2970`、跨路由内容寻址去重与 PG 全文检索、Agent/MCP 只读 Trace 自调试工具、统一单任务详情页与 Linear 风格看板重构、macOS/iOS 跨端适配与 4 条零 LLM Eval CI 门禁）
- **基线版本**：`origin/main` @ `62bf0aa74`（`v2.20.0`，当前最高迁移为 Migration `2960` `worktree_diff_comments.py`）
- **目标版本**：`v2.20.1`（`roadmap-v220` Release 2）
- **关联规范与文档**：
  - [Agent System Architecture](../agent-system.md)
  - [Product Design & UI Rules](../../design.md)
  - [RFC 0001: Model Uses Are Configurable](../../../rfc/0001-model-uses-are-configurable.md)（零硬编码模型/Provider 标识）
  - [RFC 0002: ACP-First & Warm Pool](../../../rfc/0002-acp-first-and-warm-pool.md)
  - [RFC 0003: Asynchronous Multi-Client Adaptation Workflow](../../../rfc/0003-async-client-adaptation-workflow.md)
  - [v2.20.0 ERD: 重度交互式多 Agent 工程工作台](v220-heavy-interactive-workbench-v1.zh-CN.md)

---

## 1. 背景、代码基线审计与核心不变量

### 1.1 `origin/main`（`62bf0aa74`）现状审计与能力缺口

`v2.20.0` 已在四端落地核心工程工作台底座（Worktree Live Diff + Migration `2960` + 四分屏 Keep-Alive 工作台 + 全局 `Cmd+K` + SSE `Last-Event-ID` 无丢帧恢复 + Host Credential Broker 与 `llmrec` 代理串联）。基于 `origin/main`（`62bf0aa74`）逐模块审计，`v2.20.1` 聚焦解决以下五大体验与可观测性瓶颈：

| 能力域 | 现有实现（已验证） | 关键缺口（`v2.20.1` 解决） |
| :--- | :--- | :--- |
| **任务详情页双轨割裂** | 存在三套分散入口：`web/src/pages/task-detail.tsx`（143KB，含 `overview`/`pipeline`/`room`/`agents`/`run-tree`/`sessions`/`conversation` 7 个旧 Tab，挂载在 `#tasks/:id`）、`web/src/pages/work.tsx`（168KB，工作台四分屏视图）与 `web/src/pages/work-items.tsx`（23KB，独立 Work Item 抽屉）。 | 操作者在任务列表、Work Items 与工作台之间跳转时遭遇两套不同的任务详情 UI 与冗余 7 层 Tab 堆叠；需要收敛为**唯一一个克制、高密度的统一任务工作区详情页**，并保持 `#tasks/:id` 等历史深链 100% 兼容。 |
| **任务进度总览与看板** | `web/src/pages/tasks.tsx` 仅提供扁平任务列表，`web/src/pages/work-items.tsx` 与 `fleet_pulse.py` 各自独立展示，缺少统一进度状态机视图。 | 缺少类似 Linear 的 `List ⇄ Board` 双视图任务进度总览（`Planned` → `In Progress` → `Needs You` 置顶高亮 → `Waiting` → `Done`），缺少单卡片聚合「活跃 Worker 工具微状态 + PR/CI + Diff 变更数 + 一键 Needs You 审批 + 耗时/费用」与键盘 `J/K`+`Enter` 高效流转。 |
| **原始 LLM Trace 存储、检索与自调试** | `looper/db/migrations/llm_requests.py`（Order `210`）与 `looper/db/llm_requests.py` 仅按单 `route_id` 内做 `llm_request_parts` 去重；`looper/agents/v1_domains/llm_requests.py` 仅提供按 `task_id`/`agent_id` 顺序列表与单条读取；`web/src/` 无专用 Trace 检查器组件。 | ① 跨路由/跨 Worker 重复发送的大型 `system prompt` 与工具 schema 仍重复落盘，7 天全量录制磁盘占用高；② 缺少 PostgreSQL 原生全文检索（GIN `tsvector`），无法跨提示词/工具/错误/Cache Miss 秒级检索；③ 缺少多 Agent 并发甘特瀑布图、结构化单轮请求视图与相邻轮次 **Prompt Diff**；④ Agent/MCP 缺少只读脱敏 Trace 自调试工具。 |
| **`v2.20.0` CLI 遗留缺陷** | `looper/loopercli.py:2666` 定义 `def _worktree_diff(ctx: Context, args: argparse.Namespace) -> int:`，与 `HandCommand` 统一分派约定 `(args, ctx)`（如 `_bot_rooms(args, ctx)`）参数顺序相反。 | 执行 `loopercli worktree-diff ...` 会因参数位置倒置触发 `AttributeError`；随 `v2.20.1` Track A 一并修复并补齐单测回归。 |
| **富交互卡片与 iOS 移动同步（RFC 0003）** | 桌面/Web 已有 `inline-visual-bridge` 与 `card_actions` 底座；`mobile/ios/LooperApp/Features/Workbench/WorkbenchView.swift` 与 `TaskWorkspaceDetailView.swift` 已有基础工作台与 4-Tab 详情页。 | Web 主对话流缺少统一的多选决策 `Needs You` 卡片（带推荐高亮）、Diff/Test/Architecture 内联可视化模板与跨 Bot 进度条；iOS 缺少紧凑 Linear 分组进度列表、多 Worker 实时进度条、一键 `Needs You` 审批与快捷 Mid-Turn Steer 输入栏。 |
| **远程 Devbox UI 闭环（`--on <host>`）** | `looper/agents/remote_exec.py` 与 `looper/agents/v1_domains/execution_hosts.py` 已实现受控 SSH 远程执行与 Credential Broker 反向隧道（默认关闭、fail-closed）。 | 缺少可视化主机选择器（Local Mac vs 已注册 Remote Host）、远程 Worktree 只读 Live Diff、远程终端直连视图以及将远程 dev-server 端口经 SSH 本地转发自动接入本地 Embedded Browser 预览的端到端 UI 闭环。 |

### 1.2 核心架构不变量（Hard Invariants）

1. **单一任务真相源（Zero Duplicate Task Models）**：Linear 风格任务进度看板与统一任务详情页**严禁新建平行的任务/状态表**，必须作为既有 `tasks` + `work_items` + `live_workers` + `worktree_diff` + PR/CI 元数据的统一只读聚合投影，所有写操作直接复用既有状态机 API。
2. **显式 `BASE_URL` 代理串联红线（Zero Local MITM Root CA）**：`llmrec` 录制链路严格保持 `v2.20.0` 已验证的显式 `BASE_URL` 代理串联架构（Agent → `llmrec` 本地录制代理 → Host Credential Broker → 上游 Provider），**严禁在任何文档、代码或安装脚本中要求安装本地 MITM Root CA 证书或劫持系统 TLS 信任链**。
3. **落盘零明文密钥（Pre-Hash Redaction Guarantee）**：`llmrec_blobs` 全局内容寻址去重与 PostgreSQL 全文检索索引（`search_tsv`）**必须在脱敏清洗之后计算 `content_hash` 与分词向量**；任何 API Key、OAuth Token、Cookie、Bearer Header、私钥片段在进入去重表、FTS 索引、Trace API 或 Agent/MCP 自调试工具输出前均已彻底擦除，确保磁盘零明文密钥且禁止通过哈希碰撞反推密钥。
4. **远程 Devbox Fail-Closed 边界**：远程 Worktree Live Diff 与 SSH 端口转发必须严格校验目标主机在 `execution_hosts` 已登记且 `enabled = true`，遵守 `remote_execution.enabled` 默认关闭开关与 Credential Broker 前置门禁；远程 Git Diff 复用 Track A `git_safe` 安全规则（只读、`GIT_OPTIONAL_LOCKS=0`、`--no-ext-diff`、路径穿越硬拒绝、512KB 单文件上限）；SSH 端口转发严格绑定本地回环 `127.0.0.1`（禁止 `0.0.0.0` 暴露），并在 Worker/会话结束时自动回收。
5. **默认关闭增量特性开关（Safe Rollout）**：
   - `workbench.trace_inspector.enabled`：默认 **`true`**（纯只读查询与脱敏展示，可一键关闭止损）；
   - `workbench.trace_mcp_tools.enabled`：默认 **`false`**（Agent/MCP 自主调用 `looper_trace_*` 工具开关，关闭时返回 `403 FORBIDDEN`）；
   - `remote_execution.worktree_preview.enabled`：默认 **`false`**（远程 Diff 与 SSH 端口转发预览，且额外受 `remote_execution.enabled = true` 联合门控，任一关闭即 fail-closed 返回 `403 FORBIDDEN`）。
6. **公共仓库与跨模型红线**：严格遵守 RFC 0001（零硬编码模型/Provider 标识）、RFC 0002、RFC 0003；代码、测试、Eval 用例、PR 描述与文档中零内部域名、零私密路径、零个人信息、零 AI 署名。

### 1.3 非目标（Non-Goals）

- 不引入任何外部搜索引擎或独立检索进程（禁止引入 Elasticsearch / Tantivy / 独立 Rust 索引服务），全文检索 100% 基于现有 PostgreSQL 原生 `tsvector` + `GIN`（及可选 `pg_trgm`）实现。
- 不在 `v2.20.1` 中将远程 Devbox 端口转发暴露到局域网或公网（严格仅限 `127.0.0.1` 本地回环供 Embedded Browser 预览）。
- 不在 `v2.20.1` 中保留旧版 7-Tab `task-detail.tsx` 独立视图并行维护（历史 URL 全部无损收敛至统一任务详情页，并由 Independent UX Evaluator 门禁把关）。

---

## 2. 总体架构、Migration `2970` 预留与五轨道零重叠并行设计

### 2.1 五条并行轨道与依赖关系

`v2.20.1` 划分为 **Track A / B / C / D / E** 五条轨道，各轨道文件所有权**严格互斥（零文件重叠）**。Wave 1 由 Track A 冻结后端契约、Migration `2970` 与共享注册表；Wave 2 中 Track B（Web）、Track C（macOS Desktop）、Track D（iOS Swift 6，RFC 0003）与 Track E（Zero-LLM Eval & Security/Perf 回归）可全并行推进：

```mermaid
flowchart LR
    subgraph W1["Wave 1: 后端契约冻结与 Migration 2970"]
        TA["Track A: Backend Core (looper/** + shared registries)<br/>Mig 2970 llmrec_blobs/FTS + Trace API & MCP Tools +<br/>Unified Dashboard API + Remote Diff/Port-Forward + loopercli fix"]
    end
    subgraph W2["Wave 2: 跨端交付与零 LLM CI 门禁（零文件重叠全并行）"]
        TB["Track B: Web UI (web/** ONLY)<br/>Unified Task Detail + Linear List/Board +<br/>Magpie Trace Inspector + Rich Cards + Remote Picker"]
        TC["Track C: macOS Desktop (desktop/** ONLY)<br/>Unified Detail/Board Deep-Links +<br/>Remote Port-Forward Browser/Terminal Integration"]
        TD["Track D: iOS Swift 6 RFC 0003 (mobile/ios/** ONLY)<br/>Linear Grouped Task List + Live Worker Bars +<br/>1-Tap Needs You + Quick Mid-Turn Steer"]
        TE["Track E: Zero-LLM Eval CI Gate & Security/Perf<br/>(evals/** + tests/test_v2201_*)<br/>4 SHA256 Cases (17 → 21)"]
    end
    TA --> TB
    TA --> TC
    TA --> TD
    TA --> TE
```

### 2.2 Migration 编号预留（基于 `origin/main` 最高 `2960`）

| Migration Order | 文件路径 | 归属轨道 | 变更内容 |
| :--- | :--- | :--- | :--- |
| **`2970`** | `looper/db/migrations/llmrec_blobs_and_fts.py` | **Track A** | ① 创建跨路由内容寻址去重表 `llmrec_blobs`（`content_hash` 主键、压缩载荷、引用计数、首次/末次访问时间）；② 为 `llm_requests` 增加 `system_blob_hash`、`tool_names TEXT[]`、`has_error BOOLEAN`、`cache_miss BOOLEAN`、`search_tsv TSVECTOR` 索引列及 `GIN (search_tsv)` + `GIN (tool_names)` + 过滤复合索引。 |

> **验证说明**：经审计 `origin/main`（`62bf0aa74`），当前最高迁移为 `2960`（`looper/db/migrations/worktree_diff_comments.py`）。Migration `2970` 由 `connection.ensure_schema()` 自动发现并执行，**无需修改 `looper/db/schema.sql`**；`tests/test_bridge_schema_db.py` 将自动校验其幂等性与 `rollback_ddl`。

### 2.3 共享注册表单一所有权分配（Zero Merge Conflicts）

| 共享注册表 / 核心文件 | 归属轨道 | 具体改动说明 |
| :--- | :--- | :--- |
| `looper/agents/ops/optional_capabilities.py` | **Track A 独占** | 新增 `trace_inspector_enabled()`、`trace_mcp_tools_enabled()`、`remote_worktree_preview_enabled()` 并纳入 `v1_state_key()`。 |
| `looper/agents/mobile_auth.py` | **Track A 独占** | `_READ_ONLY_DENIED_OPS` 追加 `remote_worktree.port_forward_start`、`remote_worktree.port_forward_stop`；放行只读接口 `dashboard.task_board`、`dashboard.task_workspace`、`llm_traces.*`。 |
| `tests/operation_levels.json` | **Track A 独占** | 注册 `dashboard.*`（`inside`）、`llm_traces.*`（`inside`）、`remote_worktree.diff_files`/`file_patch`/`port_forward_list`（`machine`）、`remote_worktree.port_forward_start`/`stop`（`machine`）。 |
| `looper/agents/ops/levels.py` & `looper/agents/ops/service.py` | **Track A 独占** | 注册 3 个只读脱敏自调试工具：`looper_trace_search`、`looper_trace_get_request`、`looper_trace_diff_turns`（均为 `INSIDE` 权限、只读、受 `workbench.trace_mcp_tools.enabled` 门控）。 |
| `looper/agents/mcp_server.py` / `looper/agents/http_mcp.py` | **Track A 独占** | 将上述 3 个 `looper_trace_*` 只读工具透出给内建 MCP 服务端，沿用既有工具鉴权与超时保护。 |
| `looper/loopercli.py` | **Track A 独占** | 修复 `_worktree_diff(args, ctx)` 参数倒置 bug，并按需新增 `loopercli traces search|get|diff` 快捷子命令。 |
| `tests/test_gate_pagination_browser.py` | **不触发（Track B 零新增全局启动请求）** | Track B 不在应用壳层全局启动路径新增 `/api/v1/*` 请求（看板与 Trace 数据仅在进入对应页面/打开 Inspector 面板时按需拉取），保证 Track B 100% 封闭在 `web/**`。 |
| `evals/prompt_regression/flywheel_contract_runner.py` & `evals/README.md` | **Track E 独占** | 注册 4 条 `v2.20.1` 零 LLM 合约回归用例（总数 `17 → 21`）并更新文档索引。 |

---

## 3. Track A — 后端核心（Migration `2970`、Magpie Trace API & MCP 工具、统一看板聚合、远程 Devbox Diff/端口转发与 `loopercli` 修复）

### 3.1 Migration `2970`：跨路由 `llmrec_blobs` 内容寻址去重与 PG 全文检索

#### 存储架构权衡
- **现状痛点**：既有 `llm_request_parts(route_id, sha256, body, ...)` 以 `(route_id, sha256)` 为主键，仅在**单条 route 内**去重。在多 Worker 并发协作场景下，数十个 Worker 共享几乎完全相同的 30–80KB `system prompt` 与 `tools` schema，按 route 重复落盘导致 7 天全量录制体积膨胀 5–10 倍。
- **方案设计（`looper/db/migrations/llmrec_blobs_and_fts.py`，Order `2970`）**：
  1. **跨路由全局内容寻址表 `llmrec_blobs`**：将大型静态块（`system`、`tools` 定义、长度 ≥ 512 字节的重复消息块）**先执行全量密钥脱敏（`sanitize_payload`）**，再计算规范化 JSON 的 SHA-256 `content_hash`，使用 `zlib`（等级 6）压缩后写入全局表 `llmrec_blobs`；`llm_requests.request_body` 中以 `{"$llmrec_blob": "<sha256>"}` 引用，查询还原时兼容老引用 `{"$llmrec_part": "<sha256>"}`（双读平滑过渡，7 天自然滚动淘汰旧数据）。
  2. **零外部依赖 PG 全文检索**：在 `llm_requests` 上增补轻量索引列与 `GIN` 索引，单库即可在毫秒级完成跨 `system prompt` 摘要、工具名、模型名、错误信息与缓存未命中的组合检索。

```sql
CREATE TABLE IF NOT EXISTS llmrec_blobs (
    content_hash     TEXT PRIMARY KEY
                     CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    kind             TEXT NOT NULL DEFAULT 'block'
                     CHECK (kind IN ('system', 'tools', 'message', 'block')),
    codec            TEXT NOT NULL DEFAULT 'zlib'
                     CHECK (codec IN ('zlib', 'raw')),
    body_compressed  BYTEA NOT NULL,
    raw_bytes        INTEGER NOT NULL CHECK (raw_bytes >= 0),
    compressed_bytes INTEGER NOT NULL CHECK (compressed_bytes >= 0),
    sanitized        BOOLEAN NOT NULL DEFAULT TRUE CHECK (sanitized IS TRUE),
    ref_count        INTEGER NOT NULL DEFAULT 1 CHECK (ref_count >= 0),
    first_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_llmrec_blobs_gc
    ON llmrec_blobs (ref_count, last_seen_at)
    WHERE ref_count = 0;

ALTER TABLE llm_requests
    ADD COLUMN IF NOT EXISTS system_blob_hash TEXT NULL,
    ADD COLUMN IF NOT EXISTS tool_names TEXT[] NOT NULL DEFAULT '{}'::TEXT[],
    ADD COLUMN IF NOT EXISTS has_error BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS cache_miss BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS search_tsv TSVECTOR NULL;

CREATE INDEX IF NOT EXISTS idx_llm_requests_search_tsv
    ON llm_requests USING GIN (search_tsv);

CREATE INDEX IF NOT EXISTS idx_llm_requests_tool_names
    ON llm_requests USING GIN (tool_names);

CREATE INDEX IF NOT EXISTS idx_llm_requests_task_started
    ON llm_requests (task_id, started_at DESC, id DESC)
    WHERE task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_llm_requests_error_cache
    ON llm_requests (has_error, cache_miss, started_at DESC);
```

- **回滚 DDL**：删除上述新增索引、列与 `llmrec_blobs` 表。
- **`search_tsv` 生成口径**：写入 `llm_requests` 时在应用层基于**脱敏后的**请求/响应提取受控摘要（`model`、`error`、去重 `tool_names`、`system` 前 4KB 文本、首尾 user/assistant 文本前 2KB），通过 `to_tsvector('simple', ...)` 写入（选用 `'simple'` 分词器兼顾中英文标识符、工具名与错误码精确匹配，避免英文词干化破坏函数/错误名）。
- **引用计数与安全 GC**：写入时 `INSERT INTO llmrec_blobs ... ON CONFLICT (content_hash) DO UPDATE SET ref_count = llmrec_blobs.ref_count + 1, last_seen_at = now()`；保留期清理或 `llm_requests.purge` 删除请求时在同事务扣减 `ref_count`，并由定期 GC 删除 `ref_count = 0 AND last_seen_at < now() - interval '10 minutes'` 的孤立 blob（防止并发写入竞态）。

### 3.2 Magpie 风格 Trace Inspector 与 Prompt Diff API（`/api/v1/llm_traces/*`）

新增 `looper/agents/v1_domains/llm_traces.py` 与核心引擎 `looper/agents/llmrec/trace_inspector.py`（只读、`operator_only=True`、受 `workbench.trace_inspector.enabled` 控制）：

| Operation ID | Method & Path | 核心请求字段 | 核心响应字段 |
| :--- | :--- | :--- | :--- |
| `llm_traces.search` | `POST /api/v1/llm_traces/search` | `query?` (FTS 关键词), `task_id?`, `agent_id?`, `model?`, `tool_name?`, `has_error?`, `cache_miss?`, `since?`, `until?`, `cursor_id?`, `limit?` (`1..100`, default `30`) | `items: [{id, task_id, agent_id, route_id, started_at, duration_ms, ttfb_ms, model, status, outcome, error, tool_names, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_hit_ratio, cache_miss, context_window_ratio, snippet}]`, `next_cursor_id`, `total_matched_estimate` |
| `llm_traces.waterfall` | `POST /api/v1/llm_traces/waterfall` | `task_id` (必填), `include_subworkers?` (default `true`), `limit?` (`1..500`, default `200`) | `task_id`, `axis_start_at`, `axis_end_at`, `total_duration_ms`, `lanes: [{agent_id, role, label, parent_agent_id, spans: [{request_id, turn_index, started_at, offset_ms, duration_ms, ttfb_ms, model, outcome, has_error, tool_names, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cache_miss}]}]`, `dedup_stats: {logical_bytes, compressed_bytes, saving_ratio}` |
| `llm_traces.request_detail` | `POST /api/v1/llm_traces/request_detail` | `request_id` (必填), `include_raw_json?` (default `false`) | `request: {metadata, system_blocks, tools_schema, messages, thinking_blocks, response_blocks, usage, context_window: {used_tokens, max_tokens, occupancy_ratio}, cache: {read_tokens, write_tokens, hit_ratio, status: "hit"\|"partial"\|"miss"\|"na"}, prev_request_id, next_request_id, raw_request_json?, raw_response_json?, body_sanitized: true}` |
| `llm_traces.diff_turns` | `POST /api/v1/llm_traces/diff_turns` | `base_request_id` (Turn N), `target_request_id` (Turn N+1) | `base_request_id`, `target_request_id`, `prefix_broken: bool`, `first_diverged_section: "system"\|"tools"\|"messages"\|null`, `first_diverged_index: int\|null`, `token_delta: {input_delta, cache_read_delta, cache_write_delta, estimated_bloat_cause}`, `sections: {system_diff, tools_added, tools_removed, tools_modified, messages_added_count, messages_mutated: [{index, role, summary_diff}]}` |

> **Adjacent-Turn Prompt Diff 算法要点**：按 `system` → `tools` → `messages[0..k]` 的 KV Cache 前缀顺序逐段对比 `content_hash`（优先 O(1) 哈希比对，仅在首个失配块做行级/结构化文本 diff），精准定位「第几条消息或哪个动态注入的 system/tool 段落破坏了 Prompt Cache 前缀」以及单轮 Token 膨胀来源。

### 3.3 Agent & MCP 只读脱敏自调试工具

在 `looper/agents/ops/levels.py`、`looper/agents/ops/service.py` 与 `looper/agents/mcp_server.py` / `http_mcp.py` 中新增 3 个只读工具（权限等级 `INSIDE`，受 `workbench.trace_mcp_tools.enabled` 门控，单次响应硬上限 `32KB` 防撑爆上下文）：

1. **`looper_trace_search`**：参数 `{query?, task_id?, agent_id?, tool_name?, has_error?, cache_miss?, limit? (<= 20)}` → 返回脱敏后的精简命中摘要与 `request_id` 列表。
2. **`looper_trace_get_request`**：参数 `{request_id, sections?: ["metadata"|"system"|"tools"|"messages"|"thinking"|"usage"], max_chars? (<= 24000)}` → 按需返回脱敏分段内容与缓存/上下文占用率。
3. **`looper_trace_diff_turns`**：参数 `{base_request_id, target_request_id}` → 返回前缀断裂位置、Token 增减与结构化变更摘要，使 Bot/Worker 能直接诊断自身或子 Worker 的缓存失效与上下文膨胀问题。

### 3.4 统一任务进度看板与单任务工作区聚合 API（`/api/v1/dashboard/*`）

新增 `looper/agents/v1_domains/dashboard.py`（纯只读聚合层，**零新表**，复用 `tasks`、`work_items`、`live_workers`、`worktree_diff` 计数与 PR/CI 缓存）：

- **统一状态映射（5 列 Linear 语义）**：
  | 看板列 (`board_column`) | 归集条件（零重复建模） |
  | :--- | :--- |
  | `needs_you`（置顶高亮） | 存在未处理的 `Needs You` 审批/决策项，或任务状态为 `waiting_user` / `awaiting_budget` |
  | `in_progress` | `status IN ('running', 'init')` 或关联有活跃 `live_worker`（`state IN ('starting','working')`） |
  | `planned` | `status IN ('draft', 'pending', 'ready')` 且无活跃 Worker |
  | `waiting` | `status = 'waiting'`（如等待外部 CI、跨 Bot 回复或定时唤醒） |
  | `done` | `status IN ('completed', 'failed', 'cancelled', 'stopped')` |
- **API 契约**：
  - `POST /api/v1/dashboard/task_board`：入参 `{project_id?, bot_id?, needs_you_only?, include_done?, search?, limit? (1..200)}` → 返回 `columns: {planned, in_progress, needs_you, waiting, done}` 计数与统一卡片数组 `items[]`，每条卡片一次携带 5 项高信号指标：① `active_workers`（数量 + 当前正在执行的 `tool_name`/`args_summary` 微状态）；② `project_tag` / `bot_tag`；③ `pr_status`（PR 号/CI 状态）+ `diff_changed_files` 计数；④ `needs_you` 内联决策载荷（含 `item_id`、选项与推荐项，支持卡片上 1-click 直接审批）；⑤ `elapsed_seconds` 与 `cost_usd` 胶囊。
  - `POST /api/v1/dashboard/task_workspace`：入参 `{task_id?, work_item_id?}` → 一次性解析统一任务详情页所需顶栏元数据（标题、状态、分支、绑定的 `worktree_key`、执行主机 `execution_host`、PR/CI、费用/耗时、关联 Work Item 与活跃 Worker 列表），消除旧页面打开时的多次串行瀑布请求。
- **SSE 增量推送**：既有任务、Work Item、Live Worker、`worktree_diff` 状态变更时，在 `Broadcaster` 附带推送轻量 `dashboard.task_board.updated` 事件（`{task_id, prev_column, next_column, needs_you_count, active_worker_count, ts}`），驱动看板列间实时自动流转。

### 3.5 透明远程 Devbox 只读 Diff 与 SSH 端口转发（`/api/v1/remote_worktree/*`）

新增 `looper/agents/remote_worktree.py` 与 `looper/agents/v1_domains/remote_worktree.py`（受 `remote_execution.enabled` **且** `remote_execution.worktree_preview.enabled` 双重门控，均默认 `false`）：

| Operation ID | Method & Path | 安全约束与行为 |
| :--- | :--- | :--- |
| `remote_worktree.diff_files` | `POST /api/v1/remote_worktree/diff_files` | 校验 `host_id` 在 `execution_hosts` 已登记且 `enabled=true`、`worktree_path` 位于该主机允许的 `remote_workdir` 子树内；经非交互 `ssh`（`BatchMode=yes`, `ConnectTimeout=10`, 直接 argv 执行零本地 shell 拼接）运行与 `git_safe` 等价的只读命令（`GIT_OPTIONAL_LOCKS=0`, `-c diff.external= -c core.hooksPath=/dev/null`, `git status --porcelain=v1 -z` + `git diff --numstat -z`），返回与 `worktree_diff.files` 同构 Schema。 |
| `remote_worktree.file_patch` | `POST /api/v1/remote_worktree/file_patch` | 复用 `validate_relative_repo_path` 拒绝路径穿越/`..`/NUL/`.git`；单文件上限 `512KB` / `8000` 行，二进制跳过；返回与 `worktree_diff.file_patch` 同构 Schema。 |
| `remote_worktree.port_forward_start` | `POST /api/v1/remote_worktree/port_forward_start` | 校验 `host_id` 白名单与 `remote_port`（`1024..65535`）；分配本地临时空闲端口并启动受控子进程 `ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -L 127.0.0.1:<local_port>:127.0.0.1:<remote_port> <ssh_host>`；登记生命周期与 `task_id`/`worktree_key` 绑定，单主机上限 4 条并发转发，返回 `{forward_id, local_url: "http://127.0.0.1:<local_port>", remote_port, host_id}`。 |
| `remote_worktree.port_forward_stop` | `POST /api/v1/remote_worktree/port_forward_stop` | 按 `forward_id` 终止转发子进程并回收句柄；服务 drain 或绑定 Worker/Task 结束时亦自动回收。 |
| `remote_worktree.port_forward_list` | `POST /api/v1/remote_worktree/port_forward_list` | 列出当前活跃的本地回环转发及其健康状态。 |

### 3.6 `v2.20.0` CLI 缺陷修复（`looper/loopercli.py`）

- 将 `looper/loopercli.py:2666` 的 `def _worktree_diff(ctx: Context, args: argparse.Namespace) -> int:` 修正为 `def _worktree_diff(args: argparse.Namespace, ctx: Context) -> int:`，与 `HandCommand` 调用约定完全一致；
- 在 `tests/test_loopercli_worktree_diff.py` 中补充 `files` / `patch` / `comments` / `inject` 端到端参数分派回归测试，确保 CLI 调用不再触发 `AttributeError`。

---

## 4. Track B — Web UI：统一单任务详情页、Linear 风格看板、Magpie Trace 检查器、富交互卡片与远程主机选择器（仅限 `web/**`）

> **文件所有权硬边界**：Track B **只能修改/新增 `web/**` 下的文件**，不得触碰 `looper/**`、`desktop/**`、`mobile/**`、`evals/**` 或 `tests/**`；不在全局壳层启动时新增 `/api/v1/*` 请求。

### 4.1 彻底消除双轨任务详情页：统一单任务工作区详情页

基于对 `web/src/App.tsx`、`web/src/pages/tasks.tsx`、`web/src/pages/task-detail.tsx`、`web/src/pages/work.tsx` 与 `web/src/pages/work-items.tsx` 的审计，执行如下路由与页面收敛：

1. **路由统一与历史深链零破坏**：
   - 新增唯一核心视图 `web/src/pages/task-workspace-detail.tsx`；
   - `#tasks/:id`、`#tasks/:id/:legacyTab`、`#work/task/:id` 与 Work Items 卡片点击均直接渲染/规范化跳转至统一的 `TaskWorkspaceDetailPage`，并根据 query/legacyTab 自动定位面板（如 `?pane=diff`、`?pane=trace`、`?pane=terminal`、`?pane=browser`；旧 `#tasks/:id/sessions` → Inspector Trace、`#tasks/:id/conversation` → Chat 面板）；
   - 将原 `task-detail.tsx` 瘦身为向后兼容薄包装层（转发至 `TaskWorkspaceDetailPage`），彻底消除 7 个冗余 Tab 堆叠与双套状态拉取。
2. **三区克制高密度布局**：
   - **顶栏（Slim Status & Action Bar，单行 ≤ 48px）**：返回看板按钮（保留来源筛选与滚动位）、任务标题与状态徽章、分支名 + 执行环境标识（Local Mac / Remote Host 徽章）、PR/CI 状态胶囊、累计费用/耗时、启停/重启/归档精简操作组；
   - **中央主区**：直接复用 `v2.20.0` `WorkbenchFourPaneShell` 四分屏 Keep-Alive 工作区（`Chat` / `Live Diff` / `Terminal` / `Embedded Browser`），保留滚动位、PTY 缓冲与草稿；
   - **右侧可折叠 Inspector（默认展开宽度 380px，可一键收起或切全屏模态）**：仅设 **3 个高内聚子标签**：
     1. `Progress & Live Workers`（实时工具微时间线 + 内联 Mid-Turn Steer）；
     2. `LLM Trace`（Magpie 原始 LLM Trace 检查器）；
     3. `Timeline & Collab`（Work Item 决策记录 + 跨 Bot 协作进度）。
   - **UX 门禁要求**：变更必须通过 Independent UX Evaluator 只读用户视角审计（L1/L2 导航清晰、低频细节默认折叠、可关闭可执行告警、`zh`/`en` + 亮暗主题一致）。

### 4.2 Linear 风格任务进度看板（`List ⇄ Board` 双视图）

新增 `web/src/pages/task-board.tsx`（集成进主任务入口，替代旧扁平列表默认视图，保留状态持久化）：

- **一键切换 `List ⇄ Board`**：5 列清晰流转（`Planned` → `In Progress` → `Needs You` 置顶高亮带待办计数 → `Waiting` → `Done` 默认折叠已归档）；
- **实时 SSE 自动流转**：订阅 `dashboard.task_board.updated`，任务状态或 `Needs You` 变化时平滑跨列移动，零整页闪烁；
- **全键盘效率**：支持 `J`/`K` 上下移动焦点、`Enter` 直接进入统一任务详情页、`B`/`L` 切换 Board/List、`F` 聚焦筛选栏；
- **高信号卡片设计（单卡 5 项核心信息）**：
  1. 活跃 Worker 数量 + 当前工具微状态（如 `2 workers · rg_search`）；
  2. Project / Bot 标签；
  3. PR/CI 状态徽章 + Worktree 变更文件数角标（点击直达详情页 `Live Diff` 面板）；
  4. **内联 1-Click `Needs You` 审批条**（无需离开看板即可批准/驳回或点选推荐项）；
  5. 耗时与费用胶囊。
- **返回状态保持**：新增 `web/src/lib/task-board-state.ts` 记住筛选条件（Project / Bot / Needs-You-Only / Search）、视图模式与滚动位置，从详情页返回看板时毫秒级还原。

### 4.3 Magpie 风格原始 LLM Trace 检查器 UI

新增 `web/src/components/llm-trace-inspector.tsx`、`web/src/components/llm-trace-waterfall.tsx`、`web/src/components/llm-trace-prompt-diff.tsx` 与 `web/src/lib/api-llm-traces.ts`：

1. **多 Agent 并发甘特瀑布图（Gantt Waterfall）**：Root Bot 与所有并发 Sub-Worker 对齐同一墙钟时间轴，横条颜色区分状态（成功/错误/Cache Hit/Cache Miss），悬停显示 TTFB、总耗时、Token 与调用工具，点击任意 Span 即刻在下方展开该轮详情；
2. **结构化单轮请求查看器（Per-Turn Request Viewer）**：分段折叠展示 `System Prompt`、`Tools Schema`、`Messages`、`Thinking`、`Response` 与一键复制原始脱敏 JSON；顶部展示 **Context Window 占用进度条** 与 **Prompt Cache Read/Write 命中高亮条**；
3. **相邻轮次 Prompt Diff 视图**：一键对比 Turn N 与 Turn N+1，高亮首个破坏 KV Cache 前缀的段落与新增 Token 增量，快速定位上下文膨胀元凶；
4. **搜索与 `Cmd+K` 集成**：检查器顶部提供 PG FTS 即时搜索框（支持按关键词、工具名、仅看错误、仅看 Cache Miss 过滤），并在全局 `command-palette.tsx` 中追加 `LLM Traces` 检索分组（按需输入触发，零全局启动请求）。

### 4.4 富交互卡片与透明远程 Devbox UI 闭环

- **主对话流富交互卡片**（`web/src/components/chat-rich-cards.tsx`）：
  - 结构化多选 `Needs You` 决策卡片（支持单选/多选、推荐项徽章高亮、提交后即时态反馈）；
  - Inline Visuals 标准化模板卡片（Diff 摘要、测试结果通过率条、架构 Mermaid 预览）；
  - `v2.19.0` 跨 Bot 异步协作进度条卡片（展示委派链、当前负责人与阶段进度）。
- **透明远程 Devbox 选择与预览**（`web/src/components/remote-host-picker.tsx`）：
  - 新建 Worktree / 启动 Worker 弹窗直接提供执行目标选择：`Local Mac` vs 已登记且健康的 Remote Execution Host（展示最近 `doctor` 状态）；
  - 当任务运行于 Remote Host 时：Live Diff 面板无缝切换调用 `/api/v1/remote_worktree/diff_files` 与 `file_patch`；Terminal 面板标注远程主机徽章；Embedded Browser 面板提供一键「转发远程端口预览（Forward Port）」按钮，调用 `remote_worktree.port_forward_start` 并将返回的 `http://127.0.0.1:<local_port>` 直接加载进内嵌浏览器。

---

## 5. Track C — macOS Desktop：统一详情/看板 IPC 深链与远程 Devbox 端口转发预览集成（仅限 `desktop/**`）

> **文件所有权硬边界**：Track C **只能修改/新增 `desktop/**` 下的文件**，不得触碰 `looper/**`、`web/**`、`mobile/**`、`evals/**` 或 `tests/**`。

### 5.1 统一任务详情、看板与 Trace 检查器 IPC 深链

- **`desktop/src/main/ipc-workbench.ts`**、**`desktop/src/main/main.ts`** 与 **`desktop/src/preload/preload-workspace.ts`**：
  - 支持统一深链协议与 IPC 路由：
    - `looper://dashboard?view=board&filter=needs_you` → 唤起主窗体并定位至 Linear 看板指定视图/筛选；
    - `looper://task/<taskId>?pane=chat|diff|terminal|browser&inspector=workers|trace|collab` → 唤起主窗体并直接打开统一任务详情页对应面板与右侧 Inspector 子页；
  - **`desktop/src/shell/fleet-popover.html`** & **`desktop/src/core/fleet-pulse.ts`**：
    - Fleet Popover 中点击任务跳转至统一任务详情页，新增「查看 LLM Trace」快捷入口；
    - **`desktop/src/main/sse-client.ts`**：将 `"dashboard.task_board.updated"` 加入 `RENDERER_FORWARD_TOPICS` 与 `FLEET_PULSE_TOPICS`，保证托盘角标与看板实时同步。

### 5.2 远程 Devbox SSH 端口转发预览与终端协作

- **`desktop/src/core/embedded-browser-manager.ts`** & **`desktop/src/main/ipc-embedded-browser.ts`**：
  - 校验并接受由 `remote_worktree.port_forward_start` 返回的本地回环预览 URL（严格校验 `hostname === "127.0.0.1"` 或 `"localhost"`，拒绝任意非回环地址注入）；
  - 在 Embedded Browser 顶栏/状态回调中透传 `remoteHostLabel` 与 `remotePort` 映射信息，窗口关闭或切换任务时按需通知停止孤立转发。
- **`desktop/src/core/terminal-manager.ts`**：
  - 支持为绑定 Remote Host 的 Worktree 启动受控只读/交互 SSH 终端标签，复用既定 `ssh_host` 白名单与安全 env 清理策略。

---

## 6. Track D — iOS Swift 6 移动端适配（RFC 0003，仅限 `mobile/ios/**`）

> **文件所有权硬边界**：Track D **只能修改/新增 `mobile/ios/**` 下的文件**，遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md) 异步客户端适配工作流与 Swift 6 严格并发检查。

### 6.1 `LooperKit` 数据模型与网络层扩展

- 新增 `mobile/ios/LooperKit/Sources/LooperKit/Models/TaskBoardModels.swift`：
  - 定义 `TaskBoardColumn`（`needsYou`、`inProgress`、`planned`、`waiting`、`done`）、`TaskBoardItem`（对应 `/api/v1/dashboard/task_board` 响应，含活跃 Worker 列表、工具微状态、PR/CI、Diff 计数、内联 `NeedsYouAction`、耗时与费用）及 `MidTurnSteerReceipt`（`deliveryMode: steer | queued`）。
- 扩展 `mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift` 与 `Store/LooperStore.swift`：
  - 新增 `fetchTaskBoard(projectId:botId:needsYouOnly:)`、`submitNeedsYouDecision(itemId:choiceId:note:)` 与 `sendMidTurnSteer(dispatchId:message:)`；
  - `SSEStreamClient.swift` 订阅 `dashboard.task_board.updated`，在后台/前台恢复时结合既有 `Last-Event-ID` 增量刷新看板分组，向后兼容旧版服务端（遇到 `404` 自动降级回既有 `tasks.list` + `work_items.list` 组装）。

### 6.2 `LooperApp` 紧凑 Linear 分组进度列表、1-Tap `Needs You` 与快捷 Steer

- 升级 `mobile/ios/LooperApp/Features/Workbench/WorkbenchView.swift` 与新增 `TaskBoardSectionView.swift`：
  - 顶部置顶高亮 **`Needs You`** 分组，单卡内提供 **1-Tap 决策按钮**（直接高亮推荐项，点击后乐观更新并带触觉反馈）；
  - 其下按 `In Progress` → `Waiting` → `Planned` → `Done`（默认折叠）呈现紧凑 Linear 分组列表，单行展示多 Worker 并发进度条 + 当前工具微状态（如 `editing · 14s`）+ PR/CI 状态徽章；
- 升级 `mobile/ios/LooperApp/Features/Workbench/TaskWorkspaceDetailView.swift`：
  - 底部常驻轻量 **Quick Mid-Turn Steer** 输入栏，Worker 运行中一键发送纠偏指令并清晰反馈「已实时纠偏 / 已排队」；
  - 全面遵循 `Theme.swift` 亮暗配色与 `LooperLocalization.swift` 中英文双语。

---

## 7. Track E — 零 LLM Eval CI 门禁与安全/性能回归套件（`evals/**` + `tests/test_v2201_*`）

> **文件所有权硬边界**：Track E 在 Track A 合入后启动，独占 `evals/**` 与 `tests/test_v2201_*`，不修改 `looper/**`、`web/**`、`desktop/**`、`mobile/**`。

### 7.1 四条公网安全 SHA256 签名合约用例（总数 `17 → 21`）

严格遵循 `evals/prompt_regression/flywheel_cases/schema.json` 与 `flywheel_contract_runner.py`，新增 4 条纯确定性、零 LLM、带真实 `redaction_sha256` 的回归用例：

| Case ID | Contract Target | 验证的核心安全/正确性不变量 |
| :--- | :--- | :--- |
| `llmrec-blob-dedup-zero-secret` | `llmrec_blob_dedup_zero_secret` | 校验相同大段 `system prompt` 跨多条 `route_id` 仅写入 1 条 `llmrec_blobs` 记录（`ref_count` 递增、压缩后体积显著下降），且含模拟 Bearer Token / API Key 的原始请求在落盘 `llmrec_blobs` 与 `search_tsv` 前 100% 完成脱敏，零明文密钥残留。 |
| `llm-trace-fts-and-prompt-diff` | `llm_trace_fts_and_prompt_diff` | 校验 PG `search_tsv` 精确召回按工具名、错误信息、Cache Miss 过滤的记录；校验 `llm_traces.diff_turns` 准确识别 Turn N → Turn N+1 中破坏 Prompt Cache 前缀的首个变更段落与 Token 膨胀增量。 |
| `remote-devbox-host-allowlist-fail-closed` | `remote_devbox_host_allowlist_fail_closed` | 校验未登记主机、已禁用主机、`remote_execution.worktree_preview.enabled=false` 或缺少 Credential Broker 时，远程 Diff 与端口转发 100% fail-closed 拒绝；校验路径穿越（`../`、`.git/config`）与非法端口（`< 1024`）硬拒且转发仅绑定 `127.0.0.1`。 |
| `dashboard-unified-task-work-item-aggregation` | `dashboard_unified_task_work_item_aggregation` | 校验 `/api/v1/dashboard/task_board` 对绑定同一 `task_id` 的 Task + Work Item + Live Worker 严格去重合并为单条卡片（零重复任务模型），并准确归入 5 列状态机（`needs_you` 优先级高于 `in_progress`）。 |

### 7.2 专项安全与性能回归测试（`tests/test_v2201_trace_dashboard_devbox_security_perf.py`）

- **去重与压缩基线**：模拟 20 个并发 Worker 共享 50KB `system prompt` + `tools` schema 连续 5 轮对话（100 次请求），验证 `llmrec_blobs` 物理存储相较未跨路由去重基线减少 **≥ 5×（目标 5–10×）**。
- **零明文密钥扫描**：向录制管道注入合成密钥形态，全表扫描 `llmrec_blobs`（解压后）、`llm_requests.search_tsv` 与 `looper_trace_*` 工具返回值，断言命中数严格为 `0`。
- **FTS 检索与看板聚合性能**：千条录制请求下 PG FTS 查询 P99 < 50ms；百条并发任务 + Work Items 看板聚合响应 P99 < 100ms。

---

## 8. 五轨道严格互斥文件所有权矩阵（Disjoint File Ownership）

| 轨道 | 独占新增/修改文件范围 | 严禁触碰 |
| :--- | :--- | :--- |
| **Track A（Backend Core）** | `looper/db/migrations/llmrec_blobs_and_fts.py`（Mig `2970`）、`looper/db/llm_requests.py`、`looper/agents/llmrec/capture.py`、`looper/agents/llmrec/writer.py`、`looper/agents/llmrec/trace_inspector.py`、`looper/agents/v1_domains/llm_traces.py`、`looper/agents/v1_domains/dashboard.py`、`looper/agents/remote_worktree.py`、`looper/agents/v1_domains/remote_worktree.py`、`looper/agents/ops/optional_capabilities.py`、`looper/agents/ops/levels.py`、`looper/agents/ops/service.py`、`looper/agents/mcp_server.py`、`looper/agents/http_mcp.py`、`looper/agents/mobile_auth.py`、`looper/loopercli.py`、`tests/operation_levels.json`、`tests/test_llmrec_blobs_fts*.py`、`tests/test_llm_traces*.py`、`tests/test_dashboard_board*.py`、`tests/test_remote_worktree*.py`、`tests/test_loopercli_worktree_diff.py`、`changes/v2201-track-a-*.md` | `web/**`、`desktop/**`、`mobile/**`、`evals/**`、`tests/test_v2201_*` |
| **Track B（Web UI）** | `web/src/App.tsx`、`web/src/pages/task-workspace-detail.tsx`、`web/src/pages/task-board.tsx`、`web/src/pages/task-detail.tsx`、`web/src/pages/tasks.tsx`、`web/src/pages/work.tsx`、`web/src/pages/work-items.tsx`、`web/src/lib/api-llm-traces.ts`、`web/src/lib/api-dashboard.ts`、`web/src/lib/api-remote-worktree.ts`、`web/src/lib/task-board-state.ts`、`web/src/components/llm-trace-inspector.tsx`、`web/src/components/llm-trace-waterfall.tsx`、`web/src/components/llm-trace-prompt-diff.tsx`、`web/src/components/chat-rich-cards.tsx`、`web/src/components/remote-host-picker.tsx`、`web/src/components/command-palette.tsx`、`web/src/components/work-diff-viewer.tsx`、`web/src/components/embedded-browser-pane.tsx` 及 `web/src/**/*.test.ts(x)`、`changes/v2201-track-b-*.md` | `looper/**`、`desktop/**`、`mobile/**`、`evals/**`、`tests/**` |
| **Track C（macOS Desktop）** | `desktop/src/main/main.ts`、`desktop/src/main/ipc-workbench.ts`、`desktop/src/main/ipc-embedded-browser.ts`、`desktop/src/main/sse-client.ts`、`desktop/src/core/embedded-browser-manager.ts`、`desktop/src/core/terminal-manager.ts`、`desktop/src/core/fleet-pulse.ts`、`desktop/src/preload/preload-workspace.ts`、`desktop/src/shell/fleet-popover.html` 及 `desktop/src/**/*.test.ts`、`changes/v2201-track-c-*.md` | `looper/**`、`web/**`、`mobile/**`、`evals/**`、`tests/**` |
| **Track D（iOS Swift 6）** | `mobile/ios/LooperKit/Sources/LooperKit/Models/TaskBoardModels.swift`、`mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift`、`mobile/ios/LooperKit/Sources/LooperKit/Transport/SSEStreamClient.swift`、`mobile/ios/LooperKit/Sources/LooperKit/Store/LooperStore.swift`、`mobile/ios/LooperApp/Features/Workbench/WorkbenchView.swift`、`mobile/ios/LooperApp/Features/Workbench/TaskBoardSectionView.swift`、`mobile/ios/LooperApp/Features/Workbench/TaskWorkspaceDetailView.swift`、`mobile/ios/LooperKit/Tests/**`、`changes/v2201-track-d-*.md` | `looper/**`、`web/**`、`desktop/**`、`evals/**`、`tests/**` |
| **Track E（Eval & Gate）** | `evals/prompt_regression/flywheel_cases/llmrec-blob-dedup-zero-secret.json`、`evals/prompt_regression/flywheel_cases/llm-trace-fts-and-prompt-diff.json`、`evals/prompt_regression/flywheel_cases/remote-devbox-host-allowlist-fail-closed.json`、`evals/prompt_regression/flywheel_cases/dashboard-unified-task-work-item-aggregation.json`、`evals/prompt_regression/flywheel_contract_runner.py`、`evals/README.md`、`tests/test_v2201_trace_dashboard_devbox_security_perf.py`、`changes/v2201-track-e-*.md` | `looper/**`、`web/**`、`desktop/**`、`mobile/**` |

---

## 9. 风险、可观测性与合入硬门禁

### 9.1 关键风险与缓解措施

| 风险点 | 潜在后果 | 缓解措施 |
| :--- | :--- | :--- |
| **`llmrec_blobs` 并发写入与 GC 竞态** | 刚去重引用的 blob 被 GC 误删导致请求还原缺块 | 写入与删除同事务更新 `ref_count`，GC 仅清理 `ref_count = 0` 且距 `last_seen_at` 超过 10 分钟的孤立块，且采用 `FOR UPDATE SKIP LOCKED`。 |
| **旧任务详情页书签与测试回归** | 用户保存的 `#tasks/:id/sessions` 链接失效或既有 `task-detail*.test.tsx` 大面积破坏 | `#tasks/:id` 全量无损路由至 `TaskWorkspaceDetailPage`，映射所有历史 Tab 参数；保留薄包装组件确保兼容迁移。 |
| **SSH 端口转发僵尸进程或端口泄漏** | 远端预览结束后本地残留 `ssh -L` 进程占用端口 | 转发子进程统一由后端注册表纳管，绑定 `task_id`/`worktree_key` 生命周期与进程退出清理钩子，单主机硬限 4 条并强制 `127.0.0.1` 回环绑定。 |
| **Agent 自调试工具读取超大 Trace 撑爆上下文** | 调一次 `looper_trace_get_request` 返回 200KB JSON 触发上下文溢出 | 强制 `sections` 按需分段返回 + 单次返回上限 `32KB` 截断提示，默认关闭 `workbench.trace_mcp_tools.enabled`。 |

### 9.2 可观测性埋点与验收门禁

- **核心指标**：`llmrec.blobs.hit_ratio`（去重命中率）、`llmrec.blobs.compression_ratio`（压缩比）、`llm_traces.search.latency_ms`、`llm_traces.diff_turns.prefix_broken_total`、`dashboard.task_board.latency_ms`、`remote_worktree.port_forward.active_count`、`remote_worktree.diff.errors_total`。
- **各轨道合入硬门禁**：
  1. **Track A**：`uv run --extra test python -m pytest` 全绿（含 `test_bridge_schema_db.py`、`test_git_safe.py`、`test_operation_levels.py`、`test_mobile_auth.py`、`test_loopercli_worktree_diff.py`）+ 临时 PG 库启动 `looper serve` 实测去重、FTS、Prompt Diff、看板聚合与远程 Diff Fail-Closed。
  2. **Track B**：`npm test` + `npm run build` 全绿 + Headless 浏览器验证统一任务详情页、`List ⇄ Board` 看板、Magpie 瀑布图/Prompt Diff、`zh`/`en` 亮暗主题与 `#tasks/:id` 深链兼容 + **Independent UX Evaluator 门禁通过**。
  3. **Track C**：`desktop` TypeScript 编译与单测全绿（含 `ipc-workbench.test.ts`、`sse-client.test.ts`、`embedded-browser-manager.test.ts`）。
  4. **Track D**：`swift test`（`LooperKit`）与 Xcode iOS Simulator 构建验证全绿，验证 1-Tap `Needs You` 与 Quick Mid-Turn Steer。
  5. **Track E**：`flywheel_contract_runner.py` 全部 21 条用例 100% 通过且 SHA256 合法 + `tests/test_v2201_trace_dashboard_devbox_security_perf.py` 全绿。
  6. **公共仓库终审门禁**：CI 100% 绿、未解决评审线程严格为 `0`、公共边界扫描零内部词汇与零硬编码模型名后方可 Squash Merge。
