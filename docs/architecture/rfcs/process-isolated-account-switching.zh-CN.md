# 进程隔离多账号凭证快照与零 Kill 实时热切换（ERD）

- **状态**：实施中（P1-3）
- **适用范围**：`agy`、`claude-code`、`codex`、`grok` 四种 OAuth 登录池运行时

---

## 1. 背景与问题根因

传统多账号 CLI 切换方案通常直接覆写宿主机全局凭证目录（`~/.gemini`、`~/.claude`、`~/.codex`、`~/.grok`），并在切换前强制终止所有正在运行的 CLI 进程。该方案存在两类严重缺陷：

1. **跨进程凭证覆盖（Cross-Process Credential Clobbering）**：
   - 当并发进程 A（持有账号 A）和进程 B（持有账号 B）共享同一全局凭证目录、或直接指向账号池 Vault 源文件（包括软链接到 Vault 文件）时，任一进程在后台执行 OAuth Access/Refresh Token 刷新都会就地覆写凭证文件。
   - 若旧进程 A 在账号已切换至 B 后才触发 token 刷新并回写，旧进程可能把过期或属于账号 A 的凭证覆盖到全局目录，导致账号 B 会话失效、甚至引发单次消费型 Refresh Token 分叉（refresh token fork）。
2. **中断运行中任务（Process Kill Blast Radius）**：
   - 为了规避上述覆写，暴力切换方案必须在切换账号时 kill 所有正在执行的 CLI 进程，导致同一宿主机上其他会话、后台任务或并发 Worker/Reviewer 被迫中断。

**目标**：实现**进程级每账号隔离 Staging 目录 + CAS 原子写回 + 持久化三层优先级选择 + 零 Kill 常驻会话热切换**，使得在 Looper 中切换任意会话或 Agent Profile 的 OAuth 账号时：
- **绝不**修改宿主机 `~/.gemini`、`~/.claude`、`~/.codex`、`~/.grok`；
- **绝不** kill 其他正在运行的会话、任务或宿主机 CLI 进程；
- **绝不**允许并发进程 A 的 token 刷新覆盖账号 B 的凭证槽位或被旧刷新回退。

---

## 2. 进程级每账号隔离架构

### 2.1 Vault 与 Staging 分层存储布局

凭证原料与运行时进程可见目录严格解耦：

- **Vault 权威目录**（仅 Looper 控制面读写，进程不可直接作为工作 HOME 挂载）：
  ```text
  <runtime_root>/.local/accounts/<runtime>/<account_id>/
  ```
  - 目录权限固定 `0700`，文件权限固定 `0600`，写入一律使用 `O_NOFOLLOW` 临时文件 + `fsync` + `os.replace` 原子替换。
  - PostgreSQL 仅存非敏感元数据（`label`、`email_hint`、`subject_hash`、`auth_slot`、`status`、`priority`、冷却与配额窗口），原始 Token 永不落库、不进日志、不进 API 响应。

- **每账号每运行隔离 Staging 目录**（子进程唯一可见的凭证目录）：

| 运行时 | 隔离环境变量 / CLI 参数 | Vault 源文件 | 进程 Staging 路径 | 宿主机隔离保障 |
| --- | --- | --- | --- | --- |
| `agy` | `--gemini-dir <dir>` + `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` | `antigravity-oauth-token[-unified]` + `installation_id` | 单次运行：`<local>/agy/runs/<uuid>/`<br>常驻会话：`<local>/agy/sessions/<owner>/<account_id>/` | 剥离 `AGY_ACCOUNT`/`AGY_ADC_AUTH`/`AGY_LLM_GATEWAY_*`/`AGY_ACP_*`；原子复制不建指向 `~/.gemini` 的软链 |
| `claude-code` | `CLAUDE_CONFIG_DIR=<staging_dir>` | `.credentials.json` | `<local>/claude-code/pool-staging/<account_id>/<stage_id>/` | 绝不将 `CLAUDE_CONFIG_DIR` 直接指向 Vault 或 `~/.claude`；每个 `PoolAccountSelection` 持有独立 `stage_id` |
| `codex` | `env CODEX_HOME=<staging_dir>` + `cli_auth_credentials_store = "file"` | `auth.json` | 单次运行：`<local>/codex/pool-runs/<account_id>/<stage_id>/`<br>常驻会话：`<local>/codex/pool-sessions/<owner>/<account_id>/` | 独立于宿主机 `runs/` 与 `sessions/`（不触发宿主机 `linked_login` 误报），`auth.json` 原子复制为 `0600` 普通文件，shell 子进程仍指向空 `shell-home` |
| `grok` | `env GROK_HOME=<staging_dir> HOME=<staging_dir>` | `auth.json` | 单次运行：`<local>/grok/pool-runs/<account_id>/<stage_id>/`<br>常驻会话：`<local>/grok/pool-sessions/<owner>/<account_id>/` | 同上，支持 `ResidentGrok` 与 `AcpGrok` 双传输层，shell 子进程指向空 `shell-home` |

- **零行为回归保证**：当某 OAuth Provider 在 `provider_pool_accounts` 中有 0 条记录时，`select_account_for_launch` 返回 `None`，四种运行时均保持原有宿主机单账号路径逐字节不变。

---

## 3. CAS Token 写回不变量

每个运行周期结束（`RuntimeAdapter.after_run` 或常驻会话轮次结束回调）时，控制面将子进程 Staging 目录中的凭证文件尝试回写到其对应的 `<account_id>` Vault 槽位，强制满足以下 CAS（Compare-And-Swap）不变量：

1. **槽位单向绑定**：Staging 目录只能回写给创建它时绑定的单一 `account_id`（`resolve_account_dir` 校验路径严格位于 `<runtime_root>/.local/accounts/<runtime>/<account_id>` 内，拒绝路径穿越与符号链接）。
2. **每账号串行锁**：所有写回均受 `_refresh_lock(account_id)` 保护，并发进程对同一账号的回写串行执行。
3. **身份一致性校验**：
   - `agy`：`auth_slot`、`auth_method`、`refresh_token`、`subject_hash` 必须与 Vault 当前凭证匹配。
   - `claude-code`：校验 `claudeAiOauth.accessToken` 有效；若 `email` 均存在则必须一致；禁止用缺失 `refreshToken` 的 payload 覆盖已有 `refreshToken`；`expiresAt` 不可倒退。
   - `codex` / `grok`：校验 `access_token` 有效；若 `account_id`、`sub`、`email` 均存在则必须一致；若 `refresh_token` 已存在则禁止被清空；JWT `exp` / `last_refresh` 不可倒退。
4. **单调新鲜度保障**：只有当候选凭证与 Vault 当前凭证不同、且过期时间 / 刷新时间戳不早于当前 Vault 值时才接受写回；否则静默丢弃（返回 `False`），防止慢退出的旧进程覆盖较新的 Token。
5. **宿主机零触碰**：任何写回路径均只调用 `_atomic_write_private(account_dir / filename, staged_bytes)`，绝不读写宿主机 `~/.gemini`、`~/.claude`、`~/.codex`、`~/.grok`。

---

## 4. 持久化三层选择优先级

为避免新增数据库表引起并行分支迁移冲突，持久化的账号绑定和会话固定均存入既有 `system_settings` 表（JSON 映射）：

- `provider_pool.profile_bindings`：`{ "<profile_id>": "<account_id>" }`
- `provider_pool.session_pins`：`{ "<session_key>": "<account_id>" }`

服务启动或首次异步读取时由 `hydrate_bindings()` 水合至进程内线程安全缓存；无数据库连接池的纯单元测试自动安全降级为内存模式。删除账号（`remove_account`）时自动清理指向该 `account_id` 的悬空绑定与固定记录。

### 选择优先级（`select_account_for_launch` & `agent_settings._check_profile_settings`）

```text
session_pin  >  profile_binding  >  automatic quota-aware pool selection
```

1. **会话固定（`session_pin`）**：优先匹配当前会话固定账号（若 `status == "active"` 且未冷却、未被配额窗口否决、未在 `exclude` 中），确定性返回 `selection_source = "session_pin"`。
2. **Profile 绑定（`profile_binding`）**：无会话固定（或固定账号不可用）时，优先匹配该 `AgentProfile` 绑定的默认账号，返回 `selection_source = "profile_binding"`。
3. **配额感知自动池（`pool`）**：按 `priority ASC, last_used_at ASC NULLS FIRST, created_at ASC` 选择健康账号，跳过冷却中与配额已耗尽的账号，返回 `selection_source = "pool"`。
4. **不可用状态透出**：若高优先级固定/绑定账号因 `paused`、`signed_out`、冷却或配额耗尽无法选中，系统自动按顺序降级到下一可用候选，并在 `PoolAccountSelection.fallback_note` 中记录明确的不可用原因供日志与排障使用；若整个池中无 `active` 账号，`pool_launch_problem` 返回明确阻断提示。

---

## 5. 零 Kill 常驻会话热切换（Zero-Kill Hot-Switch）

当操作者调用 `POST /api/v1/provider_pool/pin_session_account` 切换某会话账号时：

1. **绑定指纹纳入账号维度**：`Launch.binding_sha256` 在 `pool_account` 非空时纳入 `(pool_account.account_id, pool_account.auth_slot)`（未启用账号池时保持原指纹不变）。因此下一轮次准备时，只要选中账号发生变化，`ResidentSession.stale(signature)` 必然判定为过期并重建到新账号的 Staging 目录。
2. **精准目标会话零 Kill 旋转**：`provider_pool.pin_session_account` 持久化新绑定后，通过 `server._managers.rotate_session_account(session_key)` 仅定位匹配该 `session_key` 的目标 `ManagerSession`：
   - **会话空闲（`not session.turn_lock.locked()`）**：仅优雅回收该目标会话的空闲常驻句柄（`session.claude.stop()`）并清除其旧的 `_pool_account_override`；下一次发消息立即以新账号隔离 Staging 目录启动。
   - **会话正在回复（`session.turn_lock.locked()`）**：**绝不 kill 正在运行的进程**，仅标记 `session.account_rotation_pending = True` 并清除旧故障切换 override；当前轮次完整结束后再自动回收旧句柄，下一轮次无缝切入新账号。
   - **零波及边界**：其他活跃会话、其他场景 Manager、运行中的 Planner/Worker/Reviewer 任务进程以及宿主机终端 CLI 进程完全不受影响。

---

## 6. HTTP v1 API 与前端设计

### 6.1 API 契约（`looper/agents/v1_domains/provider_pool.py`）

- `POST /api/v1/provider_pool/pin_session_account`（write / operator_only / mobile read-only denied）：持久化会话固定账号并触发目标会话零 Kill 热切换。
- `POST /api/v1/provider_pool/get_session_account`（read / operator_only）：读取（含持久化水合）会话当前固定账号。
- `POST /api/v1/provider_pool/bind_profile_account`（write / operator_only / mobile read-only denied）：为指定 `profile_id` 绑定或清除默认池账号。
- `POST /api/v1/provider_pool/profile_bindings`（read / operator_only）：返回所有持久化 Profile 默认账号绑定映射。

### 6.2 前端交互

- **`WorkAccountSwitcher`（`web/src/components/work-account-switcher.tsx`）**：挂载于 `ChatComposer` 底部工具栏的紧凑型账号切换胶囊（图标 + 当前账号名/邮箱提示 + 配额健康圆点）：
  - 下拉支持「自动轮转 (Auto Pool)」、当前 Provider/Runtime 下全部池账号一键热切换（成功提示「已热切换至 `<label>`，不影响其他运行中会话」）、快捷「保存当前本机登录快照」（调用 `provider_pool.import_host`）以及跳转 Settings → Providers。
  - 当未传入 `sessionKey`、无 OAuth Provider 激活或接口不可用时静默隐藏，不影响非池场景与既有组件测试。
- **`ProviderLoginPool`（`web/src/components/provider-login-pool.tsx`）**：
  - 突出「保存当前本机登录快照」按钮并明确说明进程级隔离原理（无需 kill 正在运行的进程）。
  - 新增「Agent Profile 默认账号绑定」区域，列出使用当前 Provider 的 Profile 并支持下拉绑定持久化默认账号。

---

## 7. 验证计划

1. **进程隔离与 CAS 防覆盖单测（`tests/test_account_pool_isolation.py`）**：
   - 验证 `agy`、`claude-code`、`codex`、`grok` 四种运行时并发启动 Account A 与 Account B 时生成互不相交的 `0700`/`0600` Staging 目录且绝不指向宿主机全局目录。
   - 验证 Account A 的 token 刷新 CAS 写回仅更新 Account A Vault 槽位，拒绝跨账号 / 过期回写，且 Account B 与宿主机文件字节级未变。
2. **持久化与三层优先级单测**：
   - 验证 `profile_bindings` 与 `session_pins` 经 `system_settings` 持久化并在 `reset_locks()` 模拟重启后完整水合恢复。
   - 验证 `session_pin > profile_binding > automatic quota-aware pool` 严格优先级，以及固定账号冷却/退出登录时的降级与状态反馈。
3. **零 Kill 常驻会话热切换单测**：
   - 验证切换会话 A 账号时：空闲目标会话被精准回收；运行中目标会话不被 kill 而标记 `account_rotation_pending` 于下轮生效；无关会话 B 保持运行且 `stop()` 调用次数为 0。
4. **API / 权限 / 契约测试**：
   - `tests/test_tool_levels.py`、`tests/test_api_v1_document.py`、`tests/test_provider_pool_api.py`、`tests/test_account_pool.py`、`tests/test_session_fork_and_oauth_pool.py`。
5. **前端组件测试与构建**：
   - `work-account-switcher.test.tsx`、`provider-login-pool.test.tsx`、`chat-composer.test.tsx` 及 `npm --prefix web run build`。
