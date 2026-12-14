# Provider 多账号凭证池、实时配额可观测与两层自动切号（Phase E1）

> **状态**：设计确认并进入实现（Phase E1）
> **前置路线图**：[`desktop-ux-and-agent-ergonomics-v0.zh-CN.md`](desktop-ux-and-agent-ergonomics-v0.zh-CN.md) §3.1
> **覆盖组件**：PostgreSQL 迁移 `2660` (`provider_login_pool`)、`looper/db/provider_pool.py`、`looper/agents/account_pool.py`、`looper/agents/pool_quota.py`、`looper/agents/runtimes/{agy,agy_usage,claude_code,codex}.py`、`looper/agents/tiers/{worker,planner,manager}.py`、`/api/v1/provider_pool/*`、`looper provider-pool` CLI、Web Dashboard `Settings → LLM Providers → Accounts`

---

## 1. 背景与目标

### 1.1 问题现状

1. **宿主单账号耦合与凭证覆盖风险**：
   - OAuth / CLI 类运行时（`agy`、`claude-code`、`codex`、`grok`）默认复用宿主机的单一全局登录态（macOS Login Keychain、`~/.gemini/antigravity-cli/antigravity-oauth-token[-unified]`、`~/.claude`、`~/.codex/auth.json`）。
   - 在多账号轮换场景下，切换宿主机全局登录会导致已存活的 Worker/Manager 进程在刷新 OAuth Token 时把旧账号凭据写回宿主 Keychain 或共享 symlink，造成新登录态被覆盖或被迫中断所有在跑任务。
2. **`agy 1.5.30+` 实时配额采集失效**：
   - `looper/agents/runtimes/agy_usage.py` 原先仅硬编码精确版本 `{"1.5.29": _collect_v1_5_29}`，升级至 `agy 1.5.30` 后配额采集静默跳过，且不支持多账号非侵入式后台轮询与 `disabled: true` bucket 过滤。
3. **429 缺乏同 Provider 池内无感切号**：
   - 当前单个 OAuth 账号触发 `HTTP 429` 或 `login_required` 时，`admission.py` 会直接冻结整个逻辑 `provider_id` 或立即经 `fallback_policy.py` 跨运行时/跨模型降级，无法优先在同一逻辑 Provider 下无感切到备用账号继续执行。

### 1.2 核心目标

- **文件级多账号隔离**：每个池化账号独立存放于 `<runtime_root>/.local/accounts/<runtime_type>/<account_id>/`（`0700`/`0600`），运行时进程互不干扰、绝不修改宿主机全局 Keychain 或其他账号凭据。
- **零侵入全池配额可观测**：修复 `agy_usage.py` 支持 `agy >= 1.5.22`（含 `1.5.30+`），支持活跃/非活跃账号的后台定时与按需配额采集，并保持模型零消耗（`num_turns == 0` 且零 token）。
- **两层自动切号与防惊群**：
  - **第一层（池内切号）**：按 `(account_id, quota_group)` 维护独立冷却（如 `agy` 的 `gemini` 与 `3p` 互不影响），并发 429 经 `(provider_id, account_id, quota_group)` 锁防惊群收敛，最多池内旋转 `min(3, N - 1)` 跳（含常驻 Manager/Planner 会话无缝重启/交接）。
  - **第二层（池耗尽回退）**：仅当池内全部活跃账号冷却或失效时，才冻结逻辑 `provider_id` 并进入既有 `admission.py` 排队或 `fallback_policy.py` 跨 Profile 回退。
- **零破坏向后兼容**：某 `provider_id` 在 `provider_pool_accounts` 中为 0 行时，100% 沿用既有宿主登录逻辑与 `provider_limit_windows` 契约。

---

## 2. 方案对比与选型

| 维度 | 方案 A：切换时改写宿主机全局 Keychain / `~/.codex/auth.json` | 方案 B（推荐）：Looper 私有文件凭证池 + 按运行隔离注入 + 刷新 CAS 回写 |
|---|---|---|
| 并发多账号运行 | 不支持（同一时刻全局仅 1 个账号，并发任务会互相覆写 token） | 原生支持（Worker A 用账号 1、Worker B 用账号 2，互不干扰） |
| 宿主干扰 | 高（会触发 macOS Keychain 弹窗或覆盖宿主机本地 IDE/CLI 登录） | 零干扰（只读导入宿主当前登录，后续运行完全走文件隔离模式） |
| Token 刷新安全 | 容易因旧进程刷新覆盖新账号 | 每次运行原子拷贝到私有运行目录，结束后校验 `refresh_token` / `subject_hash` 与 `expiry` 后 CAS 回写 |
| 复杂度与维护性 | 依赖大量 OS Keychain 并发锁与回滚状态机 | 跨 macOS / Linux 统一文件模型，测试可完全离线确定性覆盖 |

**结论**：采用 **方案 B**。

---

## 3. 数据模型与目录布局

### 3.1 PostgreSQL 迁移（`looper/db/migrations/provider_login_pool.py`，`order = 2660`）

1. **`provider_pool_accounts`**：池化账号元数据（**绝不存原始 OAuth Token / Refresh Token**）：
   - `account_id TEXT PRIMARY KEY`（如 `acct_<12hex>`）
   - `provider_id TEXT NOT NULL`（关联逻辑 OAuth Provider，如 `prov-agy-login`）
   - `runtime_type TEXT NOT NULL CHECK (runtime_type IN ('agy', 'claude-code', 'codex', 'grok'))`
   - `label TEXT NOT NULL`
   - `email_hint TEXT NOT NULL DEFAULT ''`（仅展示用脱敏/邮箱标识）
   - `subject_hash TEXT NOT NULL DEFAULT ''`（`iss:sub` 或 grant 的 SHA-256，用于去重）
   - `auth_slot TEXT NOT NULL DEFAULT 'default' CHECK (auth_slot IN ('default', 'legacy', 'unified'))`
   - `status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'signed_out'))`
   - `priority INTEGER NOT NULL DEFAULT 100`（越小越优先；同优先级按 `last_used_at ASC NULLS FIRST` 公平轮询）
   - `storage_relpath TEXT NOT NULL`（相对 `<runtime_root>/.local/accounts` 的安全相对路径）
   - `last_used_at TIMESTAMPTZ NULL`、`last_quota_polled_at TIMESTAMPTZ NULL`、`last_error TEXT NOT NULL DEFAULT ''`、`created_at`、`updated_at`
2. **`provider_pool_cooldowns`**：
   - 主键 `(account_id, quota_group)`，其中 `quota_group IN ('all', 'gemini', '3p')`
   - 字段：`reason`、`cooldown_until TIMESTAMPTZ NOT NULL`、`until_known BOOLEAN`、`backoff_step INTEGER`、`record_id BIGINT`、`updated_at`
3. **`provider_pool_limit_windows`**：
   - 主键 `(account_id, window_name)`
   - 字段：`provider_id`、`quota_group`、`status ('allowed'|'warning'|'rejected')`、`utilization`、`resets_at`、`window_minutes`、`source`、`record_id`、`observed_at`
   - 设计考量：保持既有 `provider_limit_windows (provider_id, window_name)` 表结构与主键不变，高优活跃账号的采集结果在 `limit_signals.enabled()` 开启时同步镜像到 `provider_limit_windows`，确保 `admission.py`、`usage_windows.py`、`self_check.py` 与现有测试零破坏。

### 3.2 本地文件凭证池目录布局

```text
<runtime_root>/.local/accounts/               # 0700
  agy/<account_id>/                           # 0700
    antigravity-oauth-token                   # 0600 (legacy slot)
    antigravity-oauth-token-unified           # 0600 (unified slot, agy 1.5.30+)
    antigravity-oauth-token-unified-session   # 0600 (unified 激活标记)
    installation_id                           # 0600
  claude-code/<account_id>/                   # 0700 (注入为 CLAUDE_CONFIG_DIR)
    .credentials.json                         # 0600
  codex/<account_id>/                         # 0700
    auth.json                                 # 0600
  grok/<account_id>/                          # 0700
    auth.json                                 # 0600
```

所有路径经 `resolve_account_dir` 校验：拒绝 `..`、绝对路径与 symlink 逃逸；写入一律 `O_NOFOLLOW` 临时文件 + `os.replace` 原子落盘。

---

## 4. 各运行时隔离与凭证刷新机制

1. **`agy`（`1.5.22+` / `1.5.30+`）**：
   - **实测结论**：`agy acp --gemini-dir <dir>` 在设置 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 时，即使保留操作者真实 `HOME`（保障 Worker 内 `git`/`ssh`/`gh` 正常工作），也会完全忽略 macOS Keychain，只读取 `<dir>/antigravity-cli/antigravity-oauth-token[-unified]`。
   - **运行前暂存（Staging）**：`stage_agy_gemini_dir` 将选中账号的对应 slot token 文件、`installation_id`（以及 `unified` 时的 `antigravity-oauth-token-unified-session`）**原子拷贝**（绝不 symlink）至 `<gemini_dir>/antigravity-cli/`，并清除对侧 slot 残留文件或旧 symlink；环境变量注入 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`、`AGY_CLI_DISABLE_AUTO_UPDATE=true`，并剔除 `AGY_ADC_AUTH`、`AGY_ACCOUNT`、`AGY_LLM_GATEWAY_*`。
   - **运行后 CAS 回写**：单次运行或配额探测结束后，在单账号 `asyncio.Lock` 下读取 `<gemini_dir>/antigravity-cli/<token_file>`；仅当 JSON 合法、与凭证池内 `refresh_token`/`subject_hash` 一致且 `access_token` 变更或 `expiry` 前进时原子回写。
   - **宿主导入（`import_host`）**：自动检测宿主当前激活 slot（`~/.gemini/antigravity-unified-session` 或文件模式 flag）；macOS 上先无弹窗检查 Keychain 存在性与解锁状态（3s 超时），再以 5s 超时读取 `service="gemini"`、`account="antigravity"|"antigravity-unified"`，并按 `go-keyring-base64:` / `go-keyring-encoded:` 解码；Linux 或文件模式直接读取 `~/.gemini/antigravity-cli/`。
2. **`claude-code`**：
   - OAuth 池化运行时在 `environment(launch)` 中设置 `CLAUDE_CONFIG_DIR=<account_dir>`（保持既有 `--setting-sources ""` 隔离标志不变）。
3. **`codex` / `grok`**：
   - OAuth 池化运行时将每次运行的隔离 home 内 `auth.json` 软链指向 `<account_dir>/auth.json`（替代宿主 `~/.codex/auth.json`），运行后仅校验对应账号目标路径，各账号独立刷新互不串号。

---

## 5. 实时配额采集与模型分组

1. **模型配额组映射 (`quota_group_for_model`)**：
   - `agy`：`^(?:google/)?(?:gemini|gemma)-|^tab_` → `gemini`；`^(?:anthropic/|openai/)?(?:claude-|gpt-|o[134](?:-|$))` → `3p`；其余 → `all`。
   - `claude-code` / `codex` / `grok`：`all`。
2. **`agy_usage.py` 升级**：
   - 版本门禁从精确字典 `{"1.5.29"}` 升级为语义版本 `>= 1.5.22`（含 `1.5.30+`），继续严格执行 `_check_model_free`（要求 `status == "SUCCESS"`、`num_turns == 0`、所有 `usage.* == 0`），一旦发现非零消耗立即拒绝并熔断。
   - 忽略 `bucket.get("disabled") is True` 的无效桶。
3. **非侵入式后台配额轮询 (`looper/agents/pool_quota.py`)**：
   - `agy`：在临时 `<runtime_root>/.local/agy/usage-probes/<uuid>` 目录下设置 `HOME=<probe_home>` + `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`，写入账号 token 与 `installation_id` 后执行 `agy usage --json`（15s 超时）；支持刷新 token CAS 回写；若返回未登录错误则标记 `signed_out`。
   - `claude-code`：读取 `<account_dir>/.credentials.json` 中的 `claudeAiOauth.accessToken`，请求 `GET https://api.anthropic.com/api/oauth/usage`（`anthropic-beta: oauth-2025-04-20`，10s 超时）记录 `claude_5h` 与 `claude_weekly`。
   - `codex`：调用 `codex_login.probe_login(target=<account_dir>/auth.json)` 验证登录健康状态。
   - `PoolQuotaPoller` 挂接在 `AgentHTTPServer` 生命周期内（默认 15 分钟周期 + 账号间 1.5s 错峰，无池化账号时静默空转；一律使用 `asyncio.timeout`，禁用 `asyncio.wait_for`）。

---

## 6. 两层自动切号与防惊群状态机

1. **选号策略 (`select_account_for_launch`)**：
   - 按 `(priority ASC, last_used_at ASC NULLS FIRST, created_at ASC)` 排序活跃账号；
   - 过滤掉：本次已尝试账号、命中 `(account_id, 'all' | quota_group)` 未过期冷却的账号、以及 20 分钟内新鲜配额窗口显示对应 `quota_group` 已 `rejected`（`utilization >= 1.0` 且 `resets_at` 仍在未来）的账号。
2. **并发防惊群 (`handle_account_failure_and_next`)**：
   - 以 `(provider_id, account_id, quota_group)` 为键加进程内 `asyncio.Lock`：同一毫秒 4 个并发 Worker 在账号 A 上同时撞 429 时，只记录一次账号 A 冷却（已知 `resets_at` 则 `resets_at + 60s`，否则指数退避 `5/10/20/40/60` 分钟），4 个调用全部收敛到健康的账号 B，避免连续跳空 B/C/D。
3. **两层回退顺序**：
   - **Worker / Reviewer**：429 或 `LOGIN` 失败时，先在同 Profile 内做池内切号（最多 `min(3, N - 1)` 跳）并写入任务进度事件 `Provider account failover: A → B`；仅当池内无可用账号时才进入 `admission.py` 冻结（冻结截止取池内最早 `cooldown_until`）并触发 `fallback_policy.py` 跨 Profile 回退。
   - **Manager / Planner 常驻会话**：若单轮遇到 `RATE_LIMIT` / `LOGIN` 且尚未对外产生副作用，停止当前常驻子进程、切到新账号重新 staging 凭证后重试该轮（`agy` 通过在 `resident_command` / signature 中携带 `pool_account` 自动触发 `AcpResidentSession` 进程重启，若跨账号 `session/load` 被拒则沿用既有上下文交接逻辑平滑开新会话）。

---

## 7. 接口、CLI 与前端契约

### 7.1 HTTP API（`/api/v1/provider_pool/*`，全部 `operator_only=True`，`read_only` 移动设备禁止写操作）

- `POST /api/v1/provider_pool/list` (`risk="read"`)：列出账号状态、优先级、脱敏 `email_hint`、slot、实时 `windows` 与活跃 `cooldowns`（绝不返回 token 或磁盘路径）。
- `POST /api/v1/provider_pool/import_host` (`risk="write"`, `credential_write=True`)：一键导入当前宿主机对应运行时登录态。
- `POST /api/v1/provider_pool/import_credential` (`risk="write"`, `credential_write=True`)：通过 `writeOnly` `credential_json` 录入独立账号凭证。
- `POST /api/v1/provider_pool/update` (`risk="write"`, `credential_write=True`)：修改 `label`、`priority`、`status`（`active` / `paused`）。
- `POST /api/v1/provider_pool/remove` (`risk="high"`, `credential_write=True`)：删除数据库记录并彻底擦除本地凭证目录。
- `POST /api/v1/provider_pool/poll_usage` (`risk="write"`)：手动触发指定账号或整个 Provider 的实时配额采集。
- `POST /api/v1/provider_pool/clear_cooldown` (`risk="write"`)：手动清除指定账号冷却并按需解除 `admission` 冻结。

### 7.2 操作者 CLI (`looper provider-pool`)

- `looper provider-pool list [--provider <id>]`
- `looper provider-pool import-host --provider <id> [--label <name>] [--priority <n>]`
- `looper provider-pool login --provider <id> [--label <name>] [--priority <n>]`（隔离临时目录登录，绝不覆盖宿主 Keychain 或活跃会话）
- `looper provider-pool poll [--provider <id>] [--account <id>]`
- `looper provider-pool update <account_id> [--label <name>] [--priority <n>] [--status active|paused]`
- `looper provider-pool clear-cooldown <account_id>`
- `looper provider-pool remove <account_id>`

### 7.3 Web Dashboard (`Settings → LLM Providers → Accounts`)

- 在 OAuth Provider 行（`agy` / `claude-code` / `codex` / `grok`）中紧邻 `Models` / `Quota` 增加 `Accounts` 折叠面板：
  - 展示各池化账号的名称、邮箱提示、slot 徽章、状态徽章（Active / Paused / Cooling down / Sign-in required）、优先级编辑、分组配额进度条与重置倒计时；
  - 提供「导入本机当前登录」「录入凭证 JSON」「刷新配额」「暂停/恢复」「清除冷却」「移除」及隔离登录 CLI 命令复制。

---

## 8. 安全边界、可观测性与验收标准

### 8.1 安全边界

- 数据库、日志、`llm_records`、API 响应与前端状态中绝不出现 `access_token`、`refresh_token`、`id_token` 或凭证绝对路径。
- 本地凭证目录 `0700`、凭证文件 `0600`，所有写入防 symlink 逃逸。
- 写接口标记 `operator_only=True` 与 `credential_write=True`，`read_only` 配对设备与 Task Manager 子进程均被拒绝。

### 8.2 可观测性

- 任务活动流与运行记录注解中记录 `pool_account_id` / `pool_account_label` 及每次池内切号事件（`Provider account failover`）。
- `/api/v1/provider_pool/list` 暴露每个账号的 `last_used_at`、`last_quota_polled_at`、`last_error`、`cooldowns` 和各配额窗口利用率。

### 8.3 验收标准

1. `provider_login_pool` 迁移（`2660`）在全新与增量 PostgreSQL 库上幂等通过，回滚干净。
2. `agy_usage.py` 在真实 `agy 1.5.30` 上成功采集 4 个分组配额窗口且 `num_turns == 0`。
3. 同一逻辑 Provider 配置 2+ 账号时，单个账号 429 自动无感切至健康账号，并发 429 防惊群不连跳多号，且 `agy` `3p` 冷却不阻塞同账号 `gemini` 请求。
4. 池内为 0 账号时，所有既有单账号运行时与 `provider_limit_windows` 测试 100% 通过。
5. Web UI `Settings → LLM Providers → Accounts` 在 Vitest 与真实浏览器渲染截图验证通过。
