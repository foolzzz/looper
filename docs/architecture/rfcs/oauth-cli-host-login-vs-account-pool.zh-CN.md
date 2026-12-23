# ERD: OAuth CLI 凭证来源可选（复用本机默认 OAuth 登录 vs 隔离账号池）

## 1. 背景与目标

Looper 支持多账号 OAuth 登录池（`provider_pool_accounts`），为 `agy`、`claude-code`、`codex`、`grok` 提供进程级隔离目录与 429 自动轮转。但在既有实现中，是否启用账号池仅由 `count_accounts(provider_id) > 0` 隐式决定：

1. **缺少显式模式选择**：只要某个 OAuth Provider 曾经导入过 1 个账号快照，所有运行都会被强制绑定到拷贝快照，用户无法在不删除已保存池账号的前提下选择“直接复用宿主机默认 OAuth 登录的 CLI”。
2. **宿主机统一会话复用不完整**：`agy` 在 `pool_account is None` 复用宿主机 OAuth 登录时，仅软链了旧版 `antigravity-cli/antigravity-oauth-token`，未同步软链统一会话标记与凭证（`antigravity-unified-session`、`antigravity-cli/antigravity-oauth-token-unified`、`antigravity-cli/antigravity-oauth-token-unified-session`、`antigravity-cli/installation_id`），且 macOS 进程沙箱（`process_confinement.py`）白名单亦未包含上述文件；当目录残留旧池副本文件时可能干扰 Keychain 登录态。
3. **健康检查与状态展示漂移**：`_pooled_oauth_coverage` 仅按 `provider_pool_accounts` 是否有 `active` 行判断，未感知 Provider 处于 `host` 复用模式。

**目标**：让每个 OAuth CLI（`agy`、`claude-code`、`codex`、`grok`）都可由用户在 **复用本机默认 OAuth 登录 (`host`)** 与 **使用隔离账号池 (`pool`)** 之间自由切换，并同时支持 Profile 级与 Session 级按需覆盖（`__host__` 哨兵），且确保 `agy` 复用宿主机默认 OAuth 登录全链路（无拷贝防 token 分叉、沙箱放行、自检口径）正确无误。

## 2. 方案设计与数据模型

复用既有 `system_settings` 键值存储，无需数据库表结构迁移：

- **Provider 级模式**：`system_settings["provider_pool.auth_modes"]` 保存 JSON 映射 `{ "<provider_id>": "host" | "pool" }`。未显式设置时默认 `"pool"`（账号池非空则走池，为空则回退宿主机登录），100% 兼容既有安装与测试。
- **Profile / Session 级覆盖哨兵**：`HOST_LOGIN_ACCOUNT_ID = "__host__"`，允许在 `provider_pool.profile_bindings` 与 `provider_pool.session_pins` 中显式指定复用本机默认登录。
- **解析优先级**（`account_pool.should_use_host_oauth_login`）：
  1. `session_pin == "__host__"` → 使用本机默认登录（`pool_account = None`）；若为具体池 `account_id` 且池非空 → 使用账号池；
  2. `profile_binding == "__host__"` → 使用本机默认登录；若为具体池 `account_id` 且池非空 → 使用账号池；
  3. `provider_auth_mode == "host"` → 使用本机默认登录（忽略 `provider_pool_accounts` 中的快照与状态）；
  4. 否则（`pool` 模式）→ 仅当 `has_pooled_accounts(provider_id)` 为真时使用账号池，否则回退本机默认登录。

## 3. 接口契约（API v1）

全部为 `operator_only=True`、`ActionLevel.INSIDE`：

- `POST /api/v1/provider_pool/modes`（`read`）：返回 `{"modes": { "<provider_id>": "host" | "pool" }}`。
- `POST /api/v1/provider_pool/set_mode`（`write`）：入参 `{"provider_id": "<id>", "mode": "host" | "pool"}`，校验目标为受支持的 OAuth Provider，持久化后清除过期的 `agy_login` 观察态并通知常驻 Manager 清理旧的 `pool_account_override`，返回 `{"provider_id", "mode", "modes"}`。
- `POST /api/v1/provider_pool/pin_session_account` 与 `bind_profile_account`：接受 `account_id = "__host__"` 作为合法值（跳过 `provider_pool_accounts` 主键查询）。

## 4. 运行时宿主机 OAuth 复用修复

- **`agy.py`（`_link_system_oauth_token`）**：按软链（绝不拷贝，避免 refresh token 分叉）同步宿主机 `~/.gemini` 下存在的统一/传统 OAuth 登录文件与 `installation_id`；宿主机不存在对应 token 文件（如 macOS Keychain 模式）时，清理私有 `--gemini-dir` 内残留的失效软链或旧池拷贝文件。
- **`process_confinement.py`**：将 `RUNTIME_ALLOW_FILES["agy-login"]` 扩展至覆盖 `antigravity-unified-session`、`antigravity-oauth-token-unified`、`antigravity-oauth-token-unified-session` 与 `installation_id`。
- **`self_check.py`（`_pooled_oauth_coverage`）**：对处于 `host` 模式的 Provider 不计入账号池覆盖，确保 `self_check` 与 `login_view` 准确检查宿主机 CLI 登录状态。

## 5. 前端交互与验收标准

- **Settings → LLM Providers → Accounts（`ProviderLoginPool`）**：顶部提供清晰的二选一模式切换（`复用本机默认 OAuth 登录 (Host CLI)` / `使用隔离账号池 (Account Pool)`），Profile 绑定下拉增加 `复用本机默认 OAuth 登录 (Host CLI)` 选项。
- **会话账号切换器（`WorkAccountSwitcher`、`ComposerProfilePill`）**：读取 `/api/v1/provider_pool/modes`，支持选择 `复用本机默认 OAuth 登录 (Host CLI)` 并准确展示当前生效模式。
- **验收标准**：
  - 后端单测覆盖 `set_provider_auth_mode`、`should_use_host_oauth_login` 优先级、`agy` 统一会话软链与残留清理、`_pooled_oauth_coverage`、v1 API 与 `operation_levels.json`；
  - 前端 Vitest 与构建通过，`tests/test_gate_pagination_browser.py` 兼容 `/api/v1/provider_pool/modes`，通过 Independent UX Evaluator 审查；
  - 本机部署并切换 `prov-agy-login` 为 `host` 模式后，真实 `agy acp` 会话在无 `/acct_*` 池目录状态下正常启动并驱动业务任务完成。
