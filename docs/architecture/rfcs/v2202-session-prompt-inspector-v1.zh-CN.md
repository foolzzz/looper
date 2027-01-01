# v2.20.2: Universal Per-Session `System Prompt` & `First User Prompt` Snapshot & Inspector

> Status: Implementation ERD (v1)  
> Scope: Backend Migration `2980`, DB & Service Layer, Source-Side Capture Hooks (`Manager` / `TaskManager` / `LiveWorkerSupervisor`), Operator Read API & CLI, Web `SessionPromptInspector`

---

## 1. 背景与目标

Looper 中存在多类会话与多种 CLI / 运行时适配器：

- **会话形态**：Bot / Operator 对话会话（默认 Manager 与自定义数字员工 Bot）、Task Coordinator 会话（含 Employee Coordinator 与 TaskManager）、Live Worker 会话（任务协作席位与直连工作台会话）。
- **运行时形态**：`claude-code`、`codex`、`agy`、`dsh`、`dsh-acp`、`grok`、`grok-acp`、`omp`、`pi`、`cursor-agent`、`api` 等。

此前只能依赖 `llmrec` HTTP 代理抓包查看底层请求；对于不经过 `llmrec` 代理的原生 OAuth / ACP / RPC CLI，或者会话尚未发起第二轮请求时，用户无法准确检查 Looper 实际拼装并下发给该会话的：

1. **`effective_system_prompt`**（按来源分块：基础人设 `base_persona`、Harness、4 层记忆 `bot_memory`、同伴目录与路由 `peer_directory`、工作区与项目上下文 `workspace_context`、工具与协作协议 `tool_and_collab_rules` 等）；
2. **`first_user_prompt`**（Turn 1 组装并下发到运行时的完整首条用户提示词，包含 Looper 注入的状态块、Resume Brief、Team Roster、Playbook 等上下文包装）；
3. **`delivery_mode`**（如实标注该运行时实际接收系统提示词的通道：`native_system_prompt` / `append_system_prompt` / `developer_instructions` / `acp_patch_or_rules_file` / `first_user_prompt_prepend` / `unknown`）。

本特性在 **Looper 源头侧（runtime-agnostic）** 捕获上述快照，复用 `llmrec_blobs` 做内容寻址去重和脱敏存储，并通过统一 API、CLI 与 Web UI 暴露给所有会话。

---

## 2. 数据库设计（Migration `2980`）

文件：`looper/db/migrations/session_prompt_snapshots.py`（`name = "session_prompt_snapshots"`，`order = pending_order = 2980`）。

### 2.1 表结构 `session_prompt_snapshots`

```sql
CREATE TABLE IF NOT EXISTS session_prompt_snapshots (
    snapshot_id                  TEXT PRIMARY KEY,
    session_key                  TEXT NOT NULL,
    session_kind                 TEXT NOT NULL
                                 CHECK (session_kind IN ('bot', 'coordinator', 'worker')),
    task_id                      TEXT NULL,
    bot_id                       TEXT NULL,
    agent_id                     TEXT NULL,
    runtime_type                 TEXT NULL,
    model                        TEXT NULL,
    delivery_mode                TEXT NOT NULL DEFAULT 'unknown',
    revision                     INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    system_prompt_blob_hash      TEXT NULL,
    system_prompt_char_count     INTEGER NOT NULL DEFAULT 0 CHECK (system_prompt_char_count >= 0),
    system_prompt_est_tokens     INTEGER NOT NULL DEFAULT 0 CHECK (system_prompt_est_tokens >= 0),
    system_prompt_sections_json  JSONB NOT NULL DEFAULT '[]'::jsonb,
    first_user_prompt_blob_hash  TEXT NULL,
    first_user_prompt_char_count INTEGER NOT NULL DEFAULT 0 CHECK (first_user_prompt_char_count >= 0),
    first_user_prompt_est_tokens INTEGER NOT NULL DEFAULT 0 CHECK (first_user_prompt_est_tokens >= 0),
    created_at                   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_session_prompt_snapshots_key_rev
    ON session_prompt_snapshots (session_key, revision);

CREATE INDEX IF NOT EXISTS idx_session_prompt_snapshots_task_created
    ON session_prompt_snapshots (task_id, created_at DESC)
    WHERE task_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_session_prompt_snapshots_bot_created
    ON session_prompt_snapshots (bot_id, created_at DESC)
    WHERE bot_id IS NOT NULL;
```

### 2.2 复用 `llmrec_blobs` 做内容寻址去重与脱敏

- 所有持久化文本（`system_prompt` 全文、每个 section 的分块文本、`first_user_prompt` 全文）在计算 SHA-256 之前，**必须**先通过 `looper.agents.llmrec.capture.redact_secret_text()` 清除 Bearer/Basic Token、API Key、JWT、PEM 私钥与常见 secret 赋值，以及 NUL 字节。
- 以 `canonical(sanitized_text)`（UTF-8 编码的 JSON 字符串）计算 64 位小写 hex SHA-256 作为 `content_hash`，并用 `zlib` 压缩写入 `llmrec_blobs`（`kind = 'system'` 或 `'message'` / `'block'`，`sanitized = TRUE`）。
- 若最新 revision 已存在且 `system_prompt_blob_hash`（与 `delivery_mode`）未变化，且 `first_user_prompt_blob_hash` 已存在，则写入为严格 no-op，避免无意义膨胀和重复增加 `ref_count`。
- 若 Turn 1 的 `first_user_prompt` 在初始仅记录了 `system_prompt` 的快照之后到达，则在事务内使用 `pg_advisory_xact_lock(hashtext(session_key))` 原子补全当前 revision 的 `first_user_prompt_*`；当后续发生 `system_prompt` 变更生成新 revision 时，自动结转 `first_user_prompt_blob_hash` / `char_count` / `est_tokens`，保证同一会话任意 revision 均能查看 Turn 1 用户提示词。

---

## 3. 各运行时 `delivery_mode` 真实映射

基于对 `looper/agents/runtimes/` 各适配器的代码核实：

| `delivery_mode` | 适用运行时与条件 | 实际通道说明 |
| --- | --- | --- |
| `native_system_prompt` | `claude-code` / `grok` / `omp` / `pi`（`REPLACE` 模式）、`codex`（`REPLACE` 模式 `model_instructions_file`）、`api`（直连 HTTP `system`/`instructions`）、ACP `session/new` 原生 `systemPrompt` 已发送 | 运行时原生系统提示词通道 |
| `append_system_prompt` | `claude-code` / `grok` / `omp` / `pi`（`APPEND` 模式） | 通过 `--append-system-prompt(-file)` 追加到运行时默认系统提示词后 |
| `developer_instructions` | `codex` / `ttadk-codex`（`APPEND` 模式） | 通过 `developer_instructions` / `AGENTS.md` 注入 |
| `acp_patch_or_rules_file` | `dsh` headless/SDK（`--patch` `personaSuffix` / `looper.yml`）、`cursor-agent`（私有运行目录 `INSTRUCTIONS_FILE`） | 通过 `--patch` 配置文件或私有规则文件注入 |
| `first_user_prompt_prepend` | `agy`、`dsh-acp`、`grok-acp` 等 ACP 运行时在未启用原生 `systemPrompt` 时 | 由 `acp_resident._build_prompt_parts()` 在 Turn 1 将 `prompt_file` 作为首个用户文本块前置发送 |
| `unknown` | 未知运行时或历史 legacy fallback | 未记录明确通道 |

---

## 4. 源头侧捕获接入点（Fail-Open）

所有捕获调用均包裹在 fail-open 保护中（异常只记 warning，绝不阻塞或中断 Bot / Coordinator / Worker 的正常回合）：

1. **Bot / Operator / Task Coordinator（`looper/agents/tiers/manager.py`）**：
   - 在 `_composed_prompt()` 构造 `SystemPrompt` 时附带精确有序分块 `sections`（`custom_prompt`、`harness`、`base_persona`、`bot_memory`、`peer_directory`、`workspace_context`、`tool_and_collab_rules`）。
   - 在 `_converse()` 组装好最终发往 `self._claude.run_turn(turn_text, ...)` 的 `turn_text` 后，异步记录 `(session_key, session_kind, task_id, bot_id, agent_id, runtime_type, model, delivery_mode, system_prompt, sections, first_user_prompt=turn_text)`。
   - 若 `coordinator_task_id` 非空，记 `session_kind="coordinator"`，否则记 `session_kind="bot"`。
2. **TaskManager Coordinator（`looper/agents/tiers/task_manager.py`）**：
   - 在执行回合前记录 `session_key=f"task-manager-{self.task_id}"`, `session_kind="coordinator"`, `system_prompt` 及首轮 `message`。
3. **Live Workers（`looper/agents/live_workers.py`）**：
   - 新增 `_render_system_prompt_sections(...)`，输出有序分块（`base_persona`、`workspace_context`、`bot_memory`、`tool_and_collab_rules`）。
   - 在 `_launch_turn_locked()` 派发首轮 `prompt` 时，异步记录 `session_key=f"worker:{dispatch_id}"`, `session_kind="worker"`, `task_id`, `agent_id`, `runtime_type`, `model`, `delivery_mode`, `system_prompt`, `sections`, `first_user_prompt=prompt`。

---

## 5. 冻结 API 与 CLI 契约

### 5.1 Operator Read API：`POST /api/v1/sessions/prompt_inspect`

- Operation ID: `sessions.prompt_inspect`
- 权限：operator-only read（`inside` 级别，非写操作）。
- 请求参数：
  - `session_key?: string`
  - `task_id?: string`
  - `worker_id?: string`
  - `bot_id?: string`
  - `revision?: integer`（默认最新 revision）
  - `compare_revision?: integer`（可选，返回相对该 revision 的统一文本 diff 与分块差异）
- 响应结构：
  - `source`: `"snapshot" | "legacy_fallback" | "empty"`
  - `session`: `{ snapshot_id, session_key, session_kind, task_id, bot_id, agent_id, runtime_type, model, delivery_mode, delivery_note, revision, created_at }`
  - `system_prompt`: `{ text, blob_hash, char_count, est_tokens, sections: [{ key, label, text, blob_hash, char_count, est_tokens, pct }] }`
  - `first_user_prompt`: `{ text, blob_hash, char_count, est_tokens, captured }`
  - `available_sessions`: `[{ session_key, session_kind, label, bot_id, agent_id, worker_id, runtime_type, model, delivery_mode, latest_revision, updated_at }]`
  - `revisions`: `[{ revision, snapshot_id, system_prompt_char_count, system_prompt_est_tokens, delivery_mode, created_at }]`
  - `diff`: `null | { from_revision, to_revision, unified_diff, section_changes: [{ key, label, status, from_chars, to_chars, delta_chars }] }`
  - `llmrec`: `{ request_count, task_id, latest_request_id }`

### 5.2 历史会话优雅降级（Legacy Fallback）

若数据库尚未记录对应快照（Migration `2980` 之前的旧会话）：
- 传入 `worker_id` 或任务下存在 live worker 时，尝试安全只读 `prompt.md`（带 256 KiB 上限和路径边界校验），返回 `source: "legacy_fallback"`；
- 传入 `bot_id` 或 Bot 会话时，回退读取该 Bot 的基础 `system_prompt` 配置，返回 `source: "legacy_fallback"`；
- 绝不抛出 500 错误。

### 5.3 CLI

`loopercli sessions prompt-inspect [--session-key KEY] [--task-id ID] [--worker-id ID] [--bot-id ID] [--revision N] [--compare-revision M]`

---

## 6. Web UI 设计（`SessionPromptInspector`）

- 新增组件：`web/src/components/session-prompt-inspector.tsx` 及单测 `web/src/components/session-prompt-inspector.test.tsx`。
- 入口接入：
  1. **Bot / Operator 对话会话顶栏（`web/src/pages/work.tsx`）**：新增简洁的「Prompt」按钮，打开当前活跃 Bot 会话的 `SessionPromptInspector` 抽屉/弹窗；
  2. **任务详情页（`web/src/pages/task-workspace-detail.tsx`）**：在顶栏 / 右侧检查器及 Live Worker 区域接入 `SessionPromptInspector`，支持在 Coordinator 与所有 Live Worker 会话间一键切换。
- 组件内容：
  - 顶部元信息条：Session 切换器、`delivery_mode` 真实通道徽标（附工具提示）、`runtime_type` / `model`、版本选择器。
  - 标签页：
    - **`System Prompt`**：按来源分块的可折叠卡片（来源徽标 + 字符数 / 估算 Token / 占比进度条）、切换查看完整原文、一键复制。
    - **`First User Prompt`**：Turn 1 发送给运行时的完整用户提示词、字符数 / 估算 Token 徽标、一键复制。
    - **`Revision Diff`**（当 `revisions.length > 1` 时显示）：选择对比版本并展示分块变化与统一 diff。
  - 底部/头部 Trace 联动：若 `llmrec.request_count > 0`，显示「查看底层 HTTP Trace」一键跳转至 Magpie Trace Inspector；若为 0（如原生 OAuth CLI），诚实提示当前展示的是 Looper 源头捕获的提示词快照。
  - 支持中英文双语与浅色/深色主题，接口不可用时清晰展示降级提示。

---

## 7. 验证计划

1. **PostgreSQL 迁移与持久化单测**（`tests/test_session_prompt_snapshots_db.py`）：
   - Migration `2980` 幂等与回滚；
   - `llmrec_blobs` 内容寻址去重与零明文秘钥（API Key / Bearer / JWT / PEM 全部脱敏后再哈希与存储）；
   - `first_user_prompt` 首次补全与跨 revision 结转；
   - 多版本 diff、多会话列表与 legacy fallback；
   - `delivery_mode` 全运行时映射校验；
   - Fail-open 行为测试。
2. **契约与注册表回归**：`tests/test_bridge_schema_db.py`、`tests/test_task_drafts_db.py`、`tests/test_tool_levels.py`、`tests/test_changelog.py`。
3. **前端验证**：`tsc --noEmit`、`npm run build`、全量 Vitest（含 `session-prompt-inspector.test.tsx`）。
4. **本地平滑上线与实测**：合并后同步主仓、重建 `web/dist`、`looper service restart --drain --no-force`、确认 Migration `2980` 生效且 `serve.log` 零错误、实测 `loopercli sessions prompt-inspect`。
