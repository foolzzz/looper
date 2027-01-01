# ERD：Looper `v2.20.0` — 重度交互式多 Agent 工程工作台（Worktree 实时 Diff/行内评论、四分屏 Keep-Alive、全局 `Cmd+K`、实时工具时间线/Mid-Turn Steer 与 SSE `Last-Event-ID` 无丢帧恢复）

- **状态**：已拍板待实施（Tier L3 — 含 DB Migration `2960`、只读安全 Git Diff/行内评论原子注入、SSE `Last-Event-ID` 断线无丢帧恢复、Web/Desktop 跨端工作台重构与零 LLM Eval CI 门禁）
- **基线版本**：`origin/main` @ `5d7ac60dc`（`v2.19.0`，紧随 Migration `2950` `bot_group_rooms.py`）
- **目标版本**：`v2.20.0`（重度交互式工作台 Part 1：Modules 1 + 2）
- **关联规范与文档**：
  - [Agent System Architecture](../agent-system.md)
  - [Product Design & UI Rules](../../design.md)
  - [RFC 0001: Model Uses Are Configurable](../../../rfc/0001-model-uses-are-configurable.md)（零硬编码模型/Provider 标识）
  - [RFC 0002: ACP-First & Warm Pool](../../../rfc/0002-acp-first-and-warm-pool.md)
  - [RFC 0003: Asynchronous Multi-Client Adaptation Workflow](../../../rfc/0003-async-client-adaptation-workflow.md)
  - [v2.19.0 ERD: 跨 Bot 异步协作网络](v219-bot-to-bot-async-collaboration-v1.zh-CN.md)

---

## 1. 背景、代码基线审计与核心不变量

### 1.1 `origin/main`（`5d7ac60dc`）现状审计与能力缺口

Looper 的核心目标场景已明确校准为**重度交互式多 Agent 工程工作台**：操作者在同一工作台内并行调度多个绑定独立 Git Worktree 的编码/评审 Worker，实时查看代码变更、逐行批注代码或页面元素、在 Worker 执行中途精准纠偏（Mid-Turn Steer），并在网络抖动、笔记本休眠唤醒或服务热重启时保持零白屏、零草稿丢失、零流式事件丢失。

基于 `origin/main`（`5d7ac60dc`）逐模块代码审计，现有底座与待补齐缺口如下：

| 能力域 | 现有实现（已验证） | 关键缺口（`v2.20.0` 解决） |
| :--- | :--- | :--- |
| **安全 Git 与 Diff** | `looper/agents/git_safe.py` 已实现受控 Git 执行（`OVERRIDES` 禁用 `diff.external`/`core.hooksPath`、allowlist env、macOS Seatbelt 沙箱），`tests/test_git_safe.py` 强制全仓 Git 调用必须经由 `git_safe`；`looper/agents/v1_domains/task_changes.py` 提供 `tasks.changes` / `tasks.diff`。 | `tasks.diff` 强绑定 `task_id`，无法直接服务独立的 Worktree / Direct Worker 会话；缺少结构化 hunk 与单文件 512KB 截断守卫；缺少数据库持久化的行内代码评论及原子批量注入。 |
| **标注 → Worker 原子注入闭环** | `looper/agents/browser/annotations.py` 与 `looper/agents/v1_domains/browser_annotations.py`（Migration `2880`）已沉淀成熟范式：`_find_target_worker` 定位活跃 Worktree Worker、Untrusted Fence 隔离外部内容、优先 `live_worker` / 兜底 `session_queue` 投递。 | 仅有浏览器页面元素标注（前端），缺少代码 Diff 行内评论（后端）的对称闭环；现有 `web/src/components/work-diff-viewer.tsx` 的评论仅存本地临时草稿并拼纯文本发聊天，无持久化状态机与并发幂等保护。 |
| **SSE `Last-Event-ID` 断线续传** | `looper/agents/broadcast.py`（`Broadcaster`）已具备 `<server_epoch>:<seq>` 单调事件 ID、`DEFAULT_RING_SIZE=500` 环形缓冲与 `replay_since()`；`http_server.py::_v1_events_stream` 已支持 `Last-Event-ID` / `last_event_id` 与 `resync_required`。 | ① `Broadcaster` 仅有条数上限（500），缺少时间窗口 TTL（5 分钟）与 `retry:`/优雅排空提示；② `looper/agents/v1_domains/operator_chat_streams.py`（活跃对话回复流）未输出 `id:` 且不支持 `Last-Event-ID` 回放；③ Web `realtime-hub.ts` 仅内存记录游标且缺少非阻塞重连提示条；④ Desktop `desktop/src/main/sse-client.ts` 重连 URL/Header 未统一携带 `Last-Event-ID` 且未转发 `worktree_diff.updated`。 |
| **Live Worker 工具时间线 & Mid-Turn Steer** | `looper/agents/v1_domains/live_workers.py` 已有 `current_activity` / `current_activity_kind` / `current_activity_started_at` 及 `_EVENT`；`looper/agents/mid_turn_input.py` 已有 `MidTurnMode`（`off`/`on_demand`/`all`）与 `can_steer()`。 | `live_worker.delta`（`tool_start`/`tool_end`）缺少标准化的 `tool_call_id`、`tool_name`、`args_summary`、`elapsed_ms`、`is_error` 字段；不支持 `Capability.MID_TURN_INPUT` 的运行时在 Steer 时缺少显式 `delivery_mode: "queued"` 降级回执；UI 缺少紧凑实时工具微时间线与内联一键 Steer 输入框。 |
| **四分屏 Keep-Alive & 全局 `Cmd+K`** | `web/src/lib/workspace-tabs-store.ts` 支持 `single`/`split-2`/`grid-4`；已有 `work-diff-viewer.tsx`、`work-terminal-drawer.tsx`、`embedded-browser-pane.tsx` 与 `command-palette.tsx`。 | 四类核心面板（`Chat`、`Live Diff`、`Terminal`、`Embedded Browser`）切换时存在卸载重建，导致滚动位置、终端缓冲、预览状态丢失；缺少按会话维度的本地草稿防丢机制；`Cmd+K` 尚未覆盖 Worktree、PR、Work Items、变更文件及面板快捷切换；Desktop `main.ts` 缺少原生菜单与 `Cmd+K` / `Cmd+1..4` 绑定。 |

### 1.2 核心架构不变量（Hard Invariants）

1. **零索引/工作区污染（Strictly Read-Only Git）**：所有 `/api/v1/worktree_diff/*` 接口必须 100% 经由 `looper/agents/git_safe.py` 执行，强制注入 `GIT_OPTIONAL_LOCKS=0` 与 `--no-ext-diff`，绝不修改 `.git/index`、工作区文件或触发任何仓库钩子/外部 diff 驱动；严格拒绝路径穿越（`..`、NUL 字节、绝对路径、逃逸 Worktree 根目录的软链）。
2. **原子防重注入（Concurrent-Safe Atomic Batch Inject）**：行内评论批量注入 Worker 时必须在单个 PostgreSQL 事务内使用 `SELECT ... FOR UPDATE SKIP LOCKED` 锁定 `status = 'open'` 的目标评论并原子推进状态，确保并发双击或双标签页点击绝不重复向 Worker 投递同一条评论。
3. **代码上下文不可信隔离（Untrusted Code Context Fence）**：注入 Worker 的消息中，操作者手写的 `body` 标记为可信操作者指令，而从仓库文件提取的代码行片段、文件路径、diff hunk 一律封装在转义安全的 `[UNTRUSTED REPO CONTENT]` 围栏中，防止恶意代码注释通过 Prompt Injection 劫持 Worker。
4. **SSE 断线无丢帧与有界降级**：主事件总线保持内存有界环形缓冲（默认 `500` 条且 `TTL = 300s`，绝不把高频 `live_worker.delta` 写入 PG 造成写放大），游标命中即零丢帧顺序回放；游标过期或服务重启（`server_epoch` 变更）时显式下发 `event: resync_required`，客户端静默拉取快照恢复且不白屏、不清空本地输入草稿。
5. **默认关闭特性开关（Safe Rollout）**：
   - `workbench.worktree_diff.enabled`：代码默认 **`false`**。关闭时 `/api/v1/worktree_diff/*` 严格 fail-closed 返回 `403 FORBIDDEN`（`reason = "feature_disabled"`），Web 端保持优雅降级不发无效请求。
   - `workbench.sse_resume.enabled`：默认 **`true`**（向后兼容增量能力；可显式置 `false` 关闭游标回放，退化为直接发 `resync_required` 便于线上排障止损）。
6. **公共仓库与跨模型红线**：严格遵守 RFC 0001（零硬编码模型/Provider 名称），严禁在代码、测试、Eval 用例或文档中引入任何内部域名、私密路径或个人信息。

### 1.3 非目标（Non-Goals）

- 不在 `v2.20.0` 中实现全功能代码编辑器（LSP/自动补全/在线保存写回仓库）；Live Diff 面板定位为**只读审阅 + 行内评论驱动 Agent 修改**。
- 不在 `v2.20.0` 中用 PostgreSQL 表持久化所有高频 SSE token delta（详见 §3.3 架构权衡）。
- 不在 `v2.20.0` 中于 iOS 端构建四分屏或交互式代码 Diff 评论 UI（按 RFC 0003，iOS 仅保持模型前向兼容，完整移动端只读审阅视图顺延至 `v2.20.1`，详见 §6）。

---

## 2. 总体架构、Migration 预留与并行开发轨道

### 2.1 四条并行轨道与严格文件边界

`v2.20.0` 划分为 **Track A / B / C / D** 四条并行轨道。各轨道文件所有权**严格互斥（零文件重叠）**，支持多编码 Worker 同时推进：

```mermaid
flowchart LR
    subgraph W1["Wave 1: 契约冻结与后端核心"]
        TA["Track A: Backend Worktree Diff + Inline Comments (Mig 2960) + SSE Resume + Tool Timeline"]
    end
    subgraph W2["Wave 2: 跨端工作台与门禁（对齐冻结契约并行）"]
        TB["Track B: Web 4-Pane Keep-Alive + Live Diff + Cmd+K + Steer + Draft (web/** ONLY)"]
        TC["Track C: macOS Desktop Shortcuts + Menu + SSE Resume + Fleet Deep-Link (desktop/** ONLY)"]
        TD["Track D: 4 Zero-LLM Eval CI Cases + Security/Perf Regression Suite"]
    end
    TA --> TB
    TA --> TC
    TA --> TD
```

### 2.2 Migration 编号预留（基于 `origin/main` 最高 `2950`）

| Migration Order | 文件路径 | 归属轨道 | 变更内容 |
| :--- | :--- | :--- | :--- |
| **`2960`** | `looper/db/migrations/worktree_diff_comments.py` | **Track A** | 创建 `worktree_diff_comments` 表及复合索引 `(worktree_key, status, created_at)`、`(worktree_key, file_path, status)`、`(injected_run_id)`。 |

> **验证说明**：经审计 `origin/main`（`5d7ac60dc`），当前最高迁移为 `2950`（`looper/db/migrations/bot_group_rooms.py`）。迁移由 `connection.ensure_schema()` 按 `order` 自动发现，**无需修改 `looper/db/schema.sql`**；`tests/test_bridge_schema_db.py` 会自动校验 Migration `2960` 的 `pending()` / `apply()` 幂等性与 `rollback_ddl`。

### 2.3 共享注册表清单与严格单一所有权（Zero Merge Conflicts）

经逐一审计仓库共享注册表，分配严格单一 Owner 如下：

| 共享注册表 / 核心文件 | 归属轨道 | 具体改动说明 |
| :--- | :--- | :--- |
| `looper/agents/ops/optional_capabilities.py` | **Track A 独占** | 新增 `worktree_diff_v1_enabled()`、`sse_resume_enabled()`，更新 `v1_state_key()`。 |
| `looper/agents/mobile_auth.py` | **Track A 独占** | `_READ_ONLY_DENIED_OPS` 追加 `worktree_diff.comment_create`、`worktree_diff.comment_update`、`worktree_diff.comments_inject`。 |
| `tests/operation_levels.json` | **Track A 独占** | 追加 `worktree_diff.*` 操作权限等级（`files`/`file_patch` 为 `machine`，评论 CRUD/注入为 `inside`）。 |
| `looper/loopercli.py` | **Track A 独占** | 新增 `loopercli worktree-diff`（`files`/`patch`/`comments`/`inject`）CLI 子命令。 |
| `looper/agents/ops/service.py` / `levels.py` / `tests/test_tool_levels.py` | **不改动** | `/api/v1/worktree_diff/*` 为 `operator_only=True` 操作者工作台 API（与 `browser.annotation_*` 同范式），不新增 Agent 内部 Tool，避免无关冲突面。 |
| `tests/test_bridge_schema_db.py` | **只读验证（Track A 运行）** | 自动发现并校验 Migration `2960`，无需修改测试源码。 |
| `tests/test_git_safe.py` | **只读验证（Track A 运行）** | 强制校验新增 Git Diff 代码 100% 走 `git_safe`，禁止添加任何白名单豁免。 |
| `tests/test_gate_pagination_browser.py` | **不触发（Track B 零新增全局启动请求）** | Track B 严格遵守不在全局启动/壳层新增 `/api/v1/*` 请求（Diff 仅在打开 Worktree Diff 面板时按需拉取），保持 Track B 100% 位于 `web/**` 内。 |
| `evals/prompt_regression/flywheel_contract_runner.py` & `evals/README.md` | **Track D 独占** | 注册 4 条 `v2.20.0` Zero-LLM 合约回归用例并更新文档索引。 |

---

## 3. Track A — 后端 Worktree 实时 Diff、行内评论原子注入、SSE `Last-Event-ID` 与 Live Worker 工具时间线

### 3.1 安全只读 Worktree Git Diff API（`/api/v1/worktree_diff/*`）

现有 `tasks.diff` 绑定 `task_id`，而重度工作台需要直接以 **`worktree_key`**（或显式授权的 `work_dir` / `dispatch_id` / `task_id` 解析出的 Worktree 路径）作为一等公民入口。

#### Worktree 路径解析与安全边界（`looper/agents/worktree_diff.py`）
1. **白名单根解析**：`worktree_key` 必须映射到已登记的 Project 根目录、活跃 `step_workspaces.path` 或活跃 `live_workers.work_dir`（绝不接受任意磁盘路径，防止任意本地仓库探测）。
2. **路径穿越硬拒绝**：所有 `file_path` 参数经 `validate_relative_repo_path(repo_root, file_path)` 严格校验：
   - 拒绝空串、含 `\x00`（NUL）、以 `/` 或 `\` 开头、含 Windows 盘符、`Path.parts` 含 `..` 或 `.git`；
   - `resolved = (repo_root / file_path).resolve()` 必须满足 `resolved.is_relative_to(repo_root.resolve())`（拦截逃逸仓库根的符号链接）；
   - 任何违规一律返回 `400 INVALID`（`error.code = "INVALID"`, `reason = "path_traversal_rejected"`）。
3. **只读受控 Git 执行**：所有命令通过 `git_safe.run_async(..., env_overrides={"GIT_OPTIONAL_LOCKS": "0"})` 执行，附加 `--no-ext-diff --no-color --no-renames`（或受控 `-M`），单命令超时 `10s`：
   - 变更文件树：`git status --porcelain=v1 -z -uall` + `git diff --numstat -z HEAD`（若指定 `base_ref`，使用 `git diff --numstat -z <base_ref>...HEAD` 与工作区合并视图）；
   - 单文件 Diff：`git diff --unified=<context_lines> --no-ext-diff --no-color -- <file_path>`（针对未跟踪文件使用有界文件读取合成 `added` hunk）。
4. **体积与二进制守卫**：
   - 文件列表上限：`MAX_DIFF_FILES = 500`（超出设置顶层 `truncated: true`）；
   - 单文件 Patch 上限：**`MAX_FILE_PATCH_BYTES = 512 * 1024`（512 KB）**，单文件最大行数 `MAX_FILE_DIFF_LINES = 8000`；超出时截断并置 `truncated: true`、`truncation_reason: "size_limit_exceeded"`；
   - 二进制检测：识别 `git diff --numstat` 返回 `-\t-` 或前 8KB 含 NUL 字节，置 `binary: true` 且 `hunks: []`、`patch: ""`。

#### API 契约（`looper/agents/v1_domains/worktree_diff.py`，`ENABLED_BY = optional_capabilities.worktree_diff_v1_enabled`）

| Operation ID | Method & Path | Risk / Level | 核心请求字段 | 核心响应字段 |
| :--- | :--- | :--- | :--- | :--- |
| `worktree_diff.files` | `POST /api/v1/worktree_diff/files` | `read` / `MACHINE` | `worktree_key`, `base_ref?`, `include_untracked?` (default `true`), `limit?` (`1..500`, default `200`) | `worktree_key`, `branch`, `base_ref`, `head_sha`, `files: [{path, old_path, status, staged, additions, deletions, binary, truncated, open_comment_count}]`, `truncated`, `total_additions`, `total_deletions` |
| `worktree_diff.file_patch` | `POST /api/v1/worktree_diff/file_patch` | `read` / `MACHINE` | `worktree_key`, `file_path`, `base_ref?`, `mode?` (`"unified"\|"split"`, default `"unified"`), `context_lines?` (`0..20`, default `3`) | `worktree_key`, `file_path`, `status`, `binary`, `truncated`, `truncation_reason`, `byte_size`, `additions`, `deletions`, `patch`, `hunks: [{header, old_start, old_count, new_start, new_count, lines: [{kind, old_line, new_line, text}]}]` |
| `worktree_diff.comment_create` | `POST /api/v1/worktree_diff/comment_create` | `write` / `INSIDE` | `worktree_key`, `file_path`, `line_start`, `line_end?`, `side` (`"old"\|"new"`), `body` (`1..4000`), `code_excerpt?` (`<= 2000`), `session_key?` | `comment: WorktreeDiffComment` |
| `worktree_diff.comment_list` | `POST /api/v1/worktree_diff/comment_list` | `read` / `INSIDE` | `worktree_key`, `file_path?`, `status?` (`"open"\|"injected"\|"resolved"\|"dismissed"`), `limit?` (`1..200`) | `comments: WorktreeDiffComment[]`, `open_count: int` |
| `worktree_diff.comment_update` | `POST /api/v1/worktree_diff/comment_update` | `write` / `INSIDE` | `comment_id`, `body?`, `status?` (`"open"\|"resolved"\|"dismissed"`) | `comment: WorktreeDiffComment` |
| `worktree_diff.comments_inject` | `POST /api/v1/worktree_diff/comments_inject` | `write` / `INSIDE` | `worktree_key`, `comment_ids?` (`1..100`, 缺省注入该 worktree 全部 `open` 评论), `dispatch_id?`, `session_key?`, `task_id?`, `delivery?` (`"steer"\|"queue"`, default `"steer"`) | `injected_count`, `comment_ids`, `injected_run_id`, `delivery_channel` (`"live_worker"\|"session_queue"\|"none"`), `delivery_mode` (`"steer"\|"queued"`), `target_dispatch_id`, `target_session_key`, `message_preview` |

### 3.2 行内代码评论表 Schema（Migration `2960`：`looper/db/migrations/worktree_diff_comments.py`）

```sql
CREATE TABLE IF NOT EXISTS worktree_diff_comments (
    comment_id       TEXT PRIMARY KEY,
    worktree_key     TEXT NOT NULL
                     CHECK (char_length(btrim(worktree_key)) BETWEEN 1 AND 256),
    file_path        TEXT NOT NULL
                     CHECK (char_length(btrim(file_path)) BETWEEN 1 AND 1024),
    line_start       INTEGER NOT NULL CHECK (line_start >= 1),
    line_end         INTEGER NOT NULL CHECK (line_end >= line_start),
    side             TEXT NOT NULL DEFAULT 'new'
                     CHECK (side IN ('old', 'new')),
    body             TEXT NOT NULL
                     CHECK (char_length(btrim(body)) BETWEEN 1 AND 4000),
    code_excerpt     TEXT NOT NULL DEFAULT ''
                     CHECK (char_length(code_excerpt) <= 2000),
    status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'injected', 'resolved', 'dismissed')),
    session_key      TEXT NULL,
    injected_run_id  TEXT NULL,
    injected_at      TIMESTAMPTZ NULL,
    created_by       TEXT NOT NULL DEFAULT 'operator',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_wt_status
    ON worktree_diff_comments (worktree_key, status, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_wt_file
    ON worktree_diff_comments (worktree_key, file_path, status);

CREATE INDEX IF NOT EXISTS idx_worktree_diff_comments_run
    ON worktree_diff_comments (injected_run_id)
    WHERE injected_run_id IS NOT NULL;
```

- **ID 规范**：`comment_id = "wdc_<12hex>"`，`injected_run_id = "wdr_<12hex>"`。
- **回滚 DDL**：`DROP TABLE IF EXISTS worktree_diff_comments;`。
- **原子批量注入事务流程（`POST /api/v1/worktree_diff/comments_inject`）**：
  1. 在 PG 事务中执行 `SELECT ... FROM worktree_diff_comments WHERE worktree_key = $1 AND status = 'open' [AND comment_id = ANY($2)] ORDER BY file_path, line_start, created_at FOR UPDATE SKIP LOCKED`。
  2. 若锁定结果为空，返回 `injected_count = 0`, `delivery_channel = "none"`（幂等安全，不报错、不重复发消息）。
  3. 生成 `injected_run_id = f"wdr_{secrets.token_hex(6)}"`，同事务内 `UPDATE worktree_diff_comments SET status = 'injected', injected_run_id = $1, injected_at = now(), updated_at = now() WHERE comment_id = ANY($2)` 并提交（先抢占锁再发外部投递；若投递抛出异常，补偿回滚为 `status = 'open', injected_run_id = NULL`）。
  4. 按 `looper/agents/browser/annotations.py` 范式构造结构化消息：操作者 `body` 作为可信指令，`file_path` / `line_start..line_end` / `side` / `code_excerpt` 统一经 `fence_untrusted_repo_content()`（复用 `untrusted_fence` 转义防逃逸）包裹。
  5. 投递目标解析：优先命中绑定同一 `worktree_key` 的活跃 `live_worker`（`state IN ('starting','working','idle')`），若 `delivery == "steer"` 且运行时具备 `Capability.MID_TURN_INPUT` 则走 `mid_turn_input` 即时 Steer（返回 `delivery_mode = "steer"`），否则自动降级为该 Worker / 绑定 `session_key` 的有序队列（返回 `delivery_mode = "queued"`）。
  6. 广播 SSE 事件 `worktree_diff.updated`：
     ```json
     {
       "type": "worktree_diff.updated",
       "worktree_key": "wt_...",
       "action": "comments_injected",
       "comment_ids": ["wdc_..."],
       "injected_run_id": "wdr_...",
       "open_count": 0,
       "ts": "2026-12-31T00:00:00Z"
     }
     ```
     （`comment_create` / `comment_update` 同样广播 `worktree_diff.updated`，`action` 为 `"comment_created"` / `"comment_updated"`）。

### 3.3 SSE `Last-Event-ID` 断线续传与架构权衡

#### 架构权衡：为什么选择「有界内存环形缓冲 + Epoch `resync_required` 兜底」而非 PG 持久事件表？

| 维度 | 方案 A：PG 持久 SSE 事件表 | 方案 B（推荐）：有界内存 Ring（`500` 条 / `300s` TTL）+ `resync_required` 快照兜底 |
| :--- | :--- | :--- |
| **写放大与延迟** | `live_worker.delta` 峰值可达 50–200 帧/秒/Worker，落盘 PG 会造成严重 WAL 写放大、连接池争抢与 P99 抖动。 | 纯内存 O(1) `deque` 追加，零 PG 写入，回放延迟 < 1ms。 |
| **休眠唤醒 / 网络抖动** | 可恢复。 | 进程未重启且在 500 条 / 5 分钟窗口内 100% 零丢帧精确回放；超出窗口下发 `resync_required`。 |
| **服务 Drain 热重启** | 跨进程可回放，但仍需处理断连期间状态折叠。 | 重启后 `server_epoch` 变更，服务端主动在排空前推送 `event: server_draining` + `retry: 1500`，重连后下发 `event: resync_required`，客户端直接拉取 PG 真相源（`live_workers.read`、`chat_messages`、`worktree_diff.comment_list`）完成无白屏无损对齐。 |
| **复杂度与运维** | 需额外清理后台任务与分表/TTL 运维。 | 极简、无存储膨胀风险，与现有 `looper/agents/broadcast.py` 完全同构。 |

**结论**：采用 **方案 B**，并在 `v2.20.0` 补齐以下三处关键缺口：

1. **`looper/agents/broadcast.py` 增强**：
   - 环形缓冲条目扩展为 `(event_id, seq, monotonic_ts, task_id, snapshot)`，新增 `ttl_seconds: float = 300.0`（5 分钟）时间窗口守卫：`replay_since(last_event_id)` 同时检查 `epoch == self._epoch`、`last_seq >= evicted_seq` 以及 `now - entry_ts <= ttl_seconds`，任一不满足即返回 `([], True)` 触发 `resync_required`。
   - 新增 `announce_draining(reason="restart", retry_ms=1500)`：在服务优雅排空（drain）前向所有在线 SSE 订阅者推送 `event: server_draining`，提示客户端保存游标并按 `retry_ms` 快速重连。
2. **`looper/agents/http_server.py::_v1_events_stream` 增强**：
   - 建连首帧附带 `retry: 2000\n`；
   - 受 `workbench.sse_resume.enabled`（默认 `true`）控制：开启时按 `Last-Event-ID`（优先 HTTP Header `Last-Event-ID`，兼容 query `last_event_id`）回放缺失事件并去重；关闭时收到非空 `Last-Event-ID` 直接下发 `event: resync_required`（`reason: "resume_disabled"`）；
   - `resync_required` 载荷统一包含 `{reason: "stale_cursor"|"epoch_mismatch"|"ttl_expired"|"resume_disabled", server_epoch, seq, current_event_id}`。
3. **`looper/agents/v1_domains/operator_chat_streams.py` 补齐游标**：
   - 为每条 `correlation_id` 回复流维护有界内存缓冲（默认 `200` 条 / `180s` TTL）与单调帧号 `id: <correlation_id>:<seq>`；
   - `operator_chat.reply_events` 支持读取 `Last-Event-ID` Header 或请求体可选字段 `last_event_id`，断线重连后无损补发漏掉的 `answer.delta` / `agent.tool` / `answer.final`，游标过期时发 `event: resync_required` 由前端回读会话历史。

### 3.4 Live Worker 工具调用微时间线与 Mid-Turn Steer 契约对齐

1. **标准化 `live_worker.delta` 工具事件元数据**（`looper/agents/live_workers.py` & `looper/agents/v1_domains/live_workers.py`）：
   - `tool_start` 载荷必含 `meta: {tool_call_id: str, tool_name: str, args_summary: str (<= 240 chars, 脱敏), started_at: ISO8601}`；
   - `tool_end` 载荷必含 `meta: {tool_call_id: str, tool_name: str, elapsed_ms: int, is_error: bool, result_preview: str (<= 240 chars)}`；
   - `live_workers.read` 返回的 `events[]` 中 `kind == "tool"` 条目同步携带上述 `metadata` 字段，确保刷新页面或 `resync_required` 后工具微时间线状态一致。
2. **跨运行时 Mid-Turn Steer 显式回执**：
   - `POST /api/v1/live_workers/send`（及 `operator_chat.send` with `delivery: "steer"`）在响应中明确返回：
     - `delivery_mode: "steer" | "queued"`
     - `fallback_reason: "runtime_no_mid_turn_input" | "worker_idle" | "mid_turn_disabled" | null`
   - 当 Worker 正在流式输出且运行时支持 `Capability.MID_TURN_INPUT` 时即时注入（`delivery_mode = "steer"`）；否则无报错降级进入有序队列（`delivery_mode = "queued"`），前端根据 `delivery_mode` 准确展示「已实时纠偏」或「已排队待本轮结束」。

---

## 4. Track B — Web 四分屏 Keep-Alive 工作台、Live Diff + 行内评论 UI、全局 `Cmd+K` 与实时工具时间线（仅限 `web/**`）

> **文件所有权硬边界**：Track B **只能修改/新增 `web/**` 下的文件**，不得触碰 `looper/**`、`desktop/**`、`evals/**` 或 `tests/**`（不新增全局启动期 `/api/v1/*` 请求，确保 `tests/test_gate_pagination_browser.py` 零回归）。

### 4.1 四分屏 Keep-Alive Worktree 工作台（`Chat + Live Diff + Terminal + Embedded Browser`）

- **Keep-Alive 渲染机制**：新增 `web/src/components/workbench-four-pane-shell.tsx` 与状态存储 `web/src/lib/workbench-pane-store.ts`（扩展自 `workspace-tabs-store.ts`）：
  - 四类核心面板（`chat`、`diff`、`terminal`、`browser`）在当前激活 Worktree 内首次访问后保持挂载（Lazy Mount + Keep-Alive），切换单屏/双分屏/四分屏布局或 Tab 时仅通过 CSS `hidden` / Grid 区域切换显隐，**绝不卸载 DOM**；
  - 自动保留：① Chat 消息列表滚动位置；② Live Diff 当前选中文件、滚动位置与未提交评论草稿；③ Terminal PTY 历史缓冲；④ Embedded Browser 当前 URL 与元素标注态。
- **每会话本地草稿持久化（Draft Persistence）**：
  - 新增 `web/src/lib/work-draft-store.ts`，以 `looper.work.draft.v2:<scope_key>` 持久化 Chat 输入框、Mid-Turn Steer 输入框及 Diff 行内评论未提交文本（节流 `250ms` 写入 `localStorage`，上限 `50` 个会话 LRU 淘汰，单条 ≤ 32KB）；
  - 发生 SSE 断线重连、`resync_required` 或页面软刷新时自动无损恢复草稿，仅在发送成功收到服务端 ACK 后清理。

### 4.2 原生 Live Diff 审阅器与行内评论闭环

- 在 `web/src/components/work-diff-viewer.tsx` 与新增 `web/src/lib/api-worktree-diff.ts` 中升级为 Worktree 一等公民审阅体验：
  - **左侧文件树**：展示 `status` 徽章（A/M/D/R/?）、`+additions / -deletions`、二进制/截断标记及单文件未处理评论计数角标；
  - **右侧 Split / Unified 切换**：消费 `worktree_diff.file_patch` 的结构化 `hunks[]`，支持点击任意代码行号（`old` 或 `new` 侧）或按住 `Shift` 选择连续行范围（`line_start..line_end`）展开内联评论框；
  - **批量原子注入按钮**：顶部工具栏常驻「发送 N 条评论给 Worker（Send N comments to Worker）」按钮，支持选择 `Steer（实时纠偏）` / `Queue（排队）` 模式调用 `worktree_diff.comments_inject`，实时响应 `worktree_diff.updated` SSE 事件更新评论状态徽章（`open` → `injected` → `resolved`）；
  - **与 M2 浏览器标注协同**：当同一 `worktree_key` 同时存在未消费的页面标注与代码评论时，工具栏展示合并提示计数，形成「页面所见即所得标注 + 代码行内评论」双闭环。

### 4.3 全局 `Cmd+K` / `Ctrl+K` Super Command Palette

- 升级 `web/src/components/command-palette.tsx` 与 `web/src/lib/shortcuts-registry.ts`：
  - 监听全局 `Cmd+K` / `Ctrl+K`（及 Desktop IPC 转发事件 `looper:open-command-palette`）；
  - 模糊检索分组覆盖：**Bots**、**Worktrees**、**PRs**、**Work Items**、**当前 Worktree 变更文件（Changed Files）**、**快捷动作**（切换四分屏 `Chat / Live Diff / Terminal / Browser`、一键 Steer 当前活跃 Worker、刷新 Diff、新建会话）；
  - 键盘全链路可达（`↑`/`↓`/`Enter`/`Esc`），低频次分组默认折叠限条，符合 Independent UX Evaluator 注意力降噪门禁与 `zh`/`en` + 亮暗主题一致规范。

### 4.4 实时 Worker 工具调用微时间线、内联 Mid-Turn Steer 与 SSE 无缝重连条

- **工具调用微时间线**（`web/src/components/live-worker-panel.tsx`）：
  - 消费标准化 `tool_start` / `tool_end` 事件，以紧凑时间线行展示：`[状态图标] tool_name · args_summary · 142ms`（执行中实时计时，错误项高亮红点可展开 `result_preview`），默认折叠过往轮次仅展开当前活跃轮次以控制视觉密度；
  - 面板底部提供**内联 Mid-Turn Steer 输入框**，Worker 处于 `working` 状态时一键发送纠偏指令并依据 `delivery_mode` 显示「已实时纠偏」/「已排队」即时反馈。
- **SSE 无缝重连与游标恢复**（`web/src/lib/realtime-hub.ts` + 新增 `web/src/components/realtime-reconnect-banner.tsx`）：
  - `REALTIME_TOPICS` 追加 `"worktree_diff.updated"`，并将 `lastEventId` 同步写入 `sessionStorage`（key: `looper.sse.lastEventId.v1`）以支撑软刷新续传；
  - 收到 `server_draining` 时按服务端 `retry_ms` 提前重连；收到 `resync_required` 时触发各面板静默快照刷新（不白屏、不丢滚动位、不丢草稿）；
  - 仅在断连超过 `1.5s` 后于工作台顶部展示轻量、可关闭、带「立即重连」按钮的非阻塞重连提示条（`zh`/`en` + 亮暗主题）。

---

## 5. Track C — macOS Desktop 原生快捷键、菜单 `Cmd+K`、四分屏切换、Fleet Deep-Link 与 SSE 续传（仅限 `desktop/**`）

> **文件所有权硬边界**：Track C **只能修改/新增 `desktop/**` 下的文件**，不得触碰 `looper/**`、`web/**`、`evals/**` 或 `tests/**`。

### 5.1 原生菜单、全局/应用级 `Cmd+K` 与四分屏快捷键

- **`desktop/src/main/main.ts`** 与 **`desktop/src/core/shortcut-manager.ts`**：
  - 应用菜单新增 `Workbench` 分组：
    - `Command Palette`：`CommandOrControl+K` → 向主工作区 WebContents 发送 IPC `looper-workspace:open-command-palette`（若主窗体最小化或隐藏则先唤起并聚焦）；
    - 四分屏焦点切换：`CommandOrControl+1`（Chat）、`CommandOrControl+2`（Live Diff）、`CommandOrControl+3`（Terminal）、`CommandOrControl+4`（Embedded Browser）→ 发送 IPC `looper-workspace:focus-pane`（payload `{pane: "chat"|"diff"|"terminal"|"browser"}`）；
    - `Toggle Live Diff`：`CommandOrControl+Shift+D` → 切换/聚焦当前 Worktree 的 Live Diff 面板。
  - **Preload 桥接**（`desktop/src/preload/preload-workspace.ts` & `desktop/src/preload/preload-shell.ts`）：暴露类型安全的只读订阅器 `onOpenCommandPalette(cb)`、`onFocusPane(cb)`、`onJumpToWorktreeDiff(cb)` 与 `sendFleetQuickSteer(payload)`。

### 5.2 Desktop `sse-client.ts` `Last-Event-ID` 断线续传与事件转发

- **`desktop/src/main/sse-client.ts`**：
  - 将 `"worktree_diff.updated"` 与 `"server_draining"` 加入 `RENDERER_FORWARD_TOPICS`；`"worktree_diff.updated"` 加入 `FLEET_PULSE_TOPICS`；
  - 修复并加固重连路径：`openStreamingHttpRequest` 在重连时同时在 HTTP 请求头写入 `Last-Event-ID: <parser.lastEventId>`（且在 `buildSseStreamUrl` 支持可选 `lastEventId` 参数作为兼容兜底）；
  - 处理 `event: server_draining` 时重置退避步数为 `0` 并按帧内 `retry_ms`（下限 `500ms`、上限 `5000ms`）主动重连；处理 `event: resync_required` 时清空过期 `lastEventId` 游标并通知 Tray / Fleet Popover / Renderer 执行快照重同步。

### 5.3 Fleet Popover 快捷 Steer 与一键跳转 Live Diff

- **`desktop/src/shell/fleet-popover.html`** 与 **`desktop/src/core/fleet-pulse.ts`**：
  - 在活跃 Worktree Worker 卡片中展示当前执行中的工具名与耗时（来自 `live_worker.delta` / `current_activity`）；
  - 提供两项一键操作：① **「查看 Diff」**（Deep-Link 唤起主窗体并发送 `looper-workspace:jump-to-diff` `{worktreeKey, dispatchId}` 直接打开对应 Worktree 的 Live Diff 面板）；② **「快速纠偏（Quick Steer）」**（Popover 内联单行输入框调用 `POST /api/v1/live_workers/send` with `delivery: "steer"`，展示 `steer`/`queued` 实时回执）。

---

## 6. iOS 客户端影响评估（RFC 0003 Triage）

遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md) 对 `mobile/ios/` 进行影响面评估：

| 评估项 | 结论 | 说明 |
| :--- | :--- | :--- |
| **交互式四分屏 & Live Diff 评论 UI** | **延后至 `v2.20.1`** | `v2.20.0` 聚焦桌面/Web 重度工程工作台；移动端小屏交互形态不同，将在 `v2.20.1` 单独设计轻量只读 Diff 审阅与快捷确认卡片。 |
| **SSE 新主题 `worktree_diff.updated` / `server_draining`** | **天然前向兼容（零破坏）** | 经审计 `mobile/ios/LooperKit/Sources/LooperKit/Transport/SSEStreamClient.swift` 与 `RealtimeStreamModels.swift`，iOS 客户端对未知 SSE event topic 采用安全忽略策略，且已支持 `Last-Event-ID` 与 `resync_required`。 |
| **Live Worker `delivery_mode` 新增字段** | **向后兼容** | 新增响应字段为纯增补（additive），Swift `Codable` 结构体自动忽略未声明字段，不破坏任何既有解码逻辑。 |

因此，`v2.20.0` **无需派发 iOS 适配子任务**；后端合入后仅需在交付报告中注明上述 RFC 0003 结论，并将 iOS 只读 Diff 审阅视图记入 `v2.20.1` 规划。

---

## 7. Track D — 零 LLM Eval CI 门禁与安全/性能回归测试（`evals/**` + 专用回归测试）

### 7.1 四条公网安全 SHA256 签名回归用例（`evals/prompt_regression/flywheel_cases/`）

严格遵循 `evals/prompt_regression/flywheel_cases/schema.json` 与 `flywheel_contract_runner.py` 规范，新增 4 条零 LLM、纯确定性、带真实 `redaction_sha256` 签名的合约回归用例：

| Case ID | Contract Target | 验证的核心安全/可靠性不变量 |
| :--- | :--- | :--- |
| `worktree-diff-path-traversal-reject` | `worktree_diff_path_traversal_reject` | 校验 `../etc/passwd`、绝对路径、`.git/config`、NUL 字节、逃逸 Worktree 根目录的软链均被 `worktree_diff.file_patch` 硬拒（`400 INVALID`, `path_traversal_rejected`），且超过 512KB 文件正确截断置 `truncated=true`。 |
| `worktree-diff-atomic-batch-inject` | `worktree_diff_atomic_batch_inject` | 校验两条并发 `comments_inject` 请求仅有一方成功锁定并注入（`FOR UPDATE SKIP LOCKED`），另一方幂等返回 `injected_count=0`，且注入消息中代码上下文完整落入 `[UNTRUSTED REPO CONTENT]` 围栏。 |
| `sse-last-event-id-replay-and-resync` | `sse_last_event_id_replay_and_resync` | 校验有效 `<epoch>:<seq>` 游标零丢帧按序回放缺失事件；校验跨 `epoch`（模拟重启）、超容量淘汰及超 300s TTL 游标均准确下发 `event: resync_required` 且不漏不乱序。 |
| `live-worker-mid-turn-steer-streaming` | `live_worker_mid_turn_steer_streaming` | 校验 Worker 正在流式输出且执行工具期间发送 `delivery="steer"`：支持 `MID_TURN_INPUT` 的运行时立即注入返回 `delivery_mode="steer"`；不支持的运行时安全降级返回 `delivery_mode="queued"` 且不丢指令、不中断工具微时间线事件完整性。 |

### 7.2 专用安全与性能回归测试（`tests/test_v220_workbench_security_perf.py`）

- **安全边界测试**：恶意 `.git/config`（含自定义 `diff.external`）通过 `git_safe` 被完全屏蔽；512KB 边界文件 + 二进制文件 + 200 文件变更树响应耗时 P99 < 300ms（本地测试仓基线）。
- **并发与断连测试**：10 并发 `comments_inject` 压测总注入次数严格等于 `open` 评论数（零重复投递）；SSE 环形缓冲 500 条满载压测内存占用有界且回放延迟 < 5ms。

---

## 8. 轨道间严格互斥文件所有权矩阵（Disjoint File Ownership）

| 轨道 | 独占新增/修改文件范围 | 严禁触碰 |
| :--- | :--- | :--- |
| **Track A（Backend）** | `looper/db/migrations/worktree_diff_comments.py`（Mig `2960`）、`looper/db/worktree_diff_comments.py`、`looper/agents/worktree_diff.py`、`looper/agents/v1_domains/worktree_diff.py`、`looper/agents/broadcast.py`、`looper/agents/http_server.py`、`looper/agents/v1_domains/operator_chat_streams.py`、`looper/agents/live_workers.py`、`looper/agents/v1_domains/live_workers.py`、`looper/agents/ops/optional_capabilities.py`、`looper/agents/mobile_auth.py`、`looper/loopercli.py`、`tests/operation_levels.json`、`tests/test_worktree_diff*.py`、`tests/test_sse_resume*.py`、`changes/v220-track-a-*.md` | `web/**`、`desktop/**`、`mobile/**`、`evals/**`、`looper/agents/ops/service.py`、`looper/agents/ops/levels.py`、`tests/test_tool_levels.py` |
| **Track B（Web）** | `web/src/lib/api-worktree-diff.ts`、`web/src/lib/workbench-pane-store.ts`、`web/src/lib/work-draft-store.ts`、`web/src/lib/realtime-hub.ts`、`web/src/lib/shortcuts-registry.ts`、`web/src/components/workbench-four-pane-shell.tsx`、`web/src/components/realtime-reconnect-banner.tsx`、`web/src/components/work-diff-viewer.tsx`、`web/src/components/command-palette.tsx`、`web/src/components/live-worker-panel.tsx`、`web/src/pages/work.tsx` 及 `web/src/**/*.test.ts(x)`、`changes/v220-track-b-*.md` | `looper/**`、`desktop/**`、`mobile/**`、`evals/**`、`tests/**` |
| **Track C（Desktop）** | `desktop/src/main/main.ts`、`desktop/src/main/sse-client.ts`、`desktop/src/core/shortcut-manager.ts`、`desktop/src/core/fleet-pulse.ts`、`desktop/src/preload/preload-workspace.ts`、`desktop/src/preload/preload-shell.ts`、`desktop/src/shell/fleet-popover.html` 及 `desktop/src/**/*.test.ts`、`changes/v220-track-c-*.md` | `looper/**`、`web/**`、`mobile/**`、`evals/**`、`tests/**` |
| **Track D（Eval & Gate）** | `evals/prompt_regression/flywheel_cases/worktree-diff-path-traversal-reject.json`、`evals/prompt_regression/flywheel_cases/worktree-diff-atomic-batch-inject.json`、`evals/prompt_regression/flywheel_cases/sse-last-event-id-replay-and-resync.json`、`evals/prompt_regression/flywheel_cases/live-worker-mid-turn-steer-streaming.json`、`evals/prompt_regression/flywheel_contract_runner.py`、`evals/README.md`、`tests/test_v220_workbench_security_perf.py`、`changes/v220-track-d-*.md` | `looper/**`、`web/**`、`desktop/**`、`mobile/**` |

---

## 9. 风险、可观测性与验收门禁

### 9.1 关键风险与缓解措施

| 风险点 | 潜在后果 | 缓解措施 |
| :--- | :--- | :--- |
| **超大仓库 / 单文件巨型 Diff** | 阻塞事件循环或撑爆浏览器内存 | `git_safe` 10s 超时 + `MAX_DIFF_FILES=500` + 单文件 `512KB` / `8000` 行截断 + 二进制跳过。 |
| **仓库内恶意 `.git/config` 或 Prompt Injection** | 服务端执行任意命令或劫持 Worker 行为 | 100% 强制经由 `git_safe`（`tests/test_git_safe.py` 门禁）+ 注入代码片段强制 `[UNTRUSTED REPO CONTENT]` 围栏。 |
| **并发双击「发送评论给 Worker」** | Worker 收到重复指令造成冗余改动 | PG `SELECT ... FOR UPDATE SKIP LOCKED` 原子抢占 + `injected_run_id` 追踪。 |
| **四分屏 Keep-Alive 内存增长** | 长时间打开多个 Worktree 导致标签页内存过高 | Keep-Alive 仅作用于当前活跃 Worktree 的 4 个面板（切换 Worktree 时释放非活跃 Worktree 的重型 DOM，保留轻量草稿与滚动位置快照）。 |

### 9.2 可观测性埋点与验证清单

- **结构化日志与指标**：记录 `worktree_diff.files` / `file_patch` 耗时与截断率、`comments_inject` 注入条数与投递通道（`steer` vs `queued`）、`sse.replay.hit` / `sse.replay.resync_required`（按 `reason` 分组）计数。
- **合入硬门禁**：
  1. **Track A**：`pytest` 全绿（含 `test_bridge_schema_db.py`、`test_git_safe.py`、`test_operation_levels.py`、`test_mobile_auth.py`）+ 独立临时 PG 库启动 `looper serve` 实测 Diff / 评论注入 / SSE 断线重放。
  2. **Track B**：`npm test` + `npm run build`（`web/dist`）全绿 + Headless 浏览器验证四分屏 Keep-Alive、`Cmd+K`、行内评论注入与 `zh`/`en` 亮暗主题 + Independent UX Evaluator 门禁通过。
  3. **Track C**：`desktop` TypeScript 编译与单测全绿（含 `sse-client.test.ts`、`shortcut-manager.test.ts`、`fleet-pulse.test.ts`）。
  4. **Track D**：`flywheel_contract_runner.py` 4 条新用例 100% 通过且 SHA256 校验合法 + `tests/test_v220_workbench_security_perf.py` 全绿。
  5. **公共边界扫描**：全仓 PR diff 零内部词汇、零硬编码模型名、CI 100% 绿且未解决评审线程为 0 后方可 Squash Merge。
