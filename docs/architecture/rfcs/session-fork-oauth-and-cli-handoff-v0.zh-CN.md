# 会话分叉、UI 一键隔离 OAuth 登录池与原生 CLI 接管技术方案（v0）

## 1. 背景与目标

在长周期多智能体协作与日常开发工作流中，操作者常遇到三类高频痛点：

1. **探索分支不可逆**：与管家（Manager）讨论到关键节点后，希望从历史中的任意一条消息分叉出一条新会话，尝试替代方案或并行推进子议题，同时保留原会话上下文不被污染。
2. **多账号 OAuth 池接入与会话归属门槛高**：账号池已支持通过 CLI 执行隔离登录与 429 自动故障转移，但操作者仍需切到终端运行命令，且无法在具体会话里按需固定使用某个池内账号（例如把高优先级工作会话固定到主力账号，其余会话自动轮转）。
3. **对话与原生终端割裂**：任务在工作区运行时，操作者常常希望通过内置工作区终端（`⌘J`）一键接管当前智能体的原生 CLI 会话（如 `claude --resume <sid>`、`codex resume <sid>`、`agy`），直接在原工作目录继续交互调试。

本方案一次性补齐上述三条主干能力，保持非破坏性、隔离安全、可降级与最小改动原则。

---

## 2. 总体架构与安全边界

### 2.1 设计原则

- **非破坏性**：分叉会话只拷贝原会话消息快照，不修改原会话记录；隔离 OAuth 登录严格使用临时目录与文件凭证存储，绝不读写宿主机 Keychain 或已有单账号登录态。
- **凭证零泄露**：OAuth 原始 token 仅落地在 `<runtime_root>/.local/accounts/<runtime>/<account_id>/`（目录 `0700`、文件 `0600`、`O_NOFOLLOW` 原子替换），不入库、不打印日志、不经 HTTP 响应返回；临时登录目录在进程结束或异常退出时通过 `finally` 彻底清理。
- **异步无阻塞**：所有后端子进程启动使用 `asyncio.create_subprocess_exec`，超时控制使用 `asyncio.timeout(...)`（禁止 `asyncio.wait_for`），文件 I/O 全部通过 `asyncio.to_thread` 下沉，不阻塞事件循环。
- **高可用兜底**：会话级固定账号在健康时优先选中；一旦固定账号变为 `paused` / `signed_out` 或进入限流冷却/配额耗尽，选号逻辑自动回退到同 Provider 下其他健康账号，不阻塞任务执行。
- **权限收敛**：所有新增接口均为 `operator_only=True`，且所有写操作均加入移动端只读设备拒绝清单（`_READ_ONLY_DENIED_OPS`）。

---

## 3. 接口与数据结构设计

### 3.1 会话分叉：`operator_chat.fork_session`

- **端点**：`POST /api/v1/operator_chat/fork_session`
- **操作级别**：`ActionLevel.INSIDE`，`risk="write"`，`operator_only=True`
- **请求体**（closed schema）：
  ```json
  {
    "session_id": "string (required, minLength=1)",
    "manager": "string (optional, default='manager')",
    "up_to_message_id": "integer | string | null (optional)",
    "title": "string | null (optional)"
  }
  ```
  - `up_to_message_id` 兼容两种定位方式：
    - 整数：按 `chat_messages.id <= up_to_message_id` 截断；
    - 字符串：按 `chat_messages.message_id` 在源会话中定位对应行 `id` 后按 `id <= target_id` 截断；未找到返回 `404 not_found`。
    - 缺省或 `null`：复制源会话全部最新消息（上限 200 条）。
- **响应体**（closed schema）：
  ```json
  {
    "session_id": "op-...",
    "manager": "manager",
    "source_session_id": "session-...",
    "copied_count": 12,
    "title": "分叉 ..."
  }
  ```
- **新会话创建策略**：
  - 默认管家（`manager == "manager"`）：优先通过 `operator_sessions.create` 创建命名操作者会话（`op-<32 hex>`）；自动标题或重名时追加短随机后缀去重；若活跃命名会话已达上限（20），降级创建 `fork-<uuid12>` 线程并调用 `chat.claim_thread` 归属给默认管家。
  - 其他舰队管家（`manager != "manager"`）：校验管家存在后，生成 `fork-<uuid12>` 线程并调用 `chat.claim_thread(new_session_id, manager_id)`。
- **消息拷贝**：
  - 在 `looper/db/chat.py` 新增 `copy_session_messages`，按时间与存储顺序（`ORDER BY id DESC LIMIT 200` 再外层 `ORDER BY id ASC`）将最多 200 条消息插入目标会话，生成新的唯一 `message_id`，保留原 `role`、`content`、`channel`、`created_at` 与投递失败标记。

### 3.2 UI 一键隔离 OAuth 登录：`provider_pool.oauth_start` / `provider_pool.oauth_poll`

- **`provider_pool.oauth_start`**
  - **端点**：`POST /api/v1/provider_pool/oauth_start`
  - **操作级别**：`ActionLevel.MACHINE`（派生本地隔离 CLI 登录子进程），`risk="write"`，`credential_write=True`，`operator_only=True`
  - **请求体**：`{ "provider_id": str, "label"?: str | null, "priority"?: int }`
  - **响应体**：`{ "job_id": str, "provider_id": str, "runtime_type": str, "state": "pending" | "awaiting_auth" | "completed" | "failed", "auth_url": str | null, "message": str }`
- **`provider_pool.oauth_poll`**
  - **端点**：`POST /api/v1/provider_pool/oauth_poll`
  - **操作级别**：`ActionLevel.INSIDE`，`risk="read"`，`operator_only=True`
  - **请求体**：`{ "job_id": str }`
  - **响应体**：`{ "job_id": str, "state": "pending" | "awaiting_auth" | "completed" | "failed", "auth_url": str | null, "account_id": str | null, "message": str, "error": str | null }`
- **隔离运行环境**：
  - 创建模式 `0700` 的独立临时目录 `tmp`：
    - `agy`：`HOME=tmp`、`USERPROFILE=tmp`、`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`、`AGY_CLI_DISABLE_AUTO_UPDATE=true`，执行 `agy login --no-browser`；
    - `claude-code`：`CLAUDE_CONFIG_DIR=tmp`、`BROWSER=true`，执行 `claude auth login`；
    - `codex` / `grok`：`CODEX_HOME=tmp`（或 `GROK_HOME=tmp`）、`BROWSER=true`，执行 `<cli> -c cli_auth_credentials_store="file" login`。
  - 异步逐行读取子进程合并输出，通过正则提取首条 `https://...` 授权链接写入 `job.auth_url` 并将状态切为 `awaiting_auth`；子进程退出码为 0 后，自动读取隔离凭证文件并调用 `import_raw_credential` 写入 `.local/accounts/` 及 `provider_pool_accounts` 表，随后置为 `completed` 并填充 `account_id`。

### 3.3 会话级账号固定：`provider_pool.pin_session_account` / `provider_pool.get_session_account`

- **内存态线程安全存储**（`looper/agents/account_pool.py`）：
  - `pin_session_account(session_key: str, account_id: str | None) -> str | None`
  - `get_pinned_account(session_key: str) -> str | None`
  - `select_account_for_launch(..., preferred_account_id: str | None = None, session_key: str | None = None)`：优先将 `preferred_account_id`（或 `session_key` 查到的固定账号）排至候选列表首位；若该账号处于 `paused` / `signed_out` / 冷却 / 配额耗尽，则自然跳过并回退到后续健康账号。
- **`provider_pool.pin_session_account`**
  - **端点**：`POST /api/v1/provider_pool/pin_session_account`
  - **操作级别**：`ActionLevel.INSIDE`，`risk="write"`，`operator_only=True`
  - **请求体**：`{ "session_key": str, "account_id"?: str | null }`（传 `null` 或空字符串清除固定，恢复自动轮转；非空时校验账号存在，否则返回 `404`）
  - **响应体**：`{ "session_key": str, "account_id": str | null }`
- **`provider_pool.get_session_account`**
  - **端点**：`POST /api/v1/provider_pool/get_session_account`
  - **操作级别**：`ActionLevel.INSIDE`，`risk="read"`，`operator_only=True`
  - **请求体**：`{ "session_key": str }`
  - **响应体**：`{ "session_key": str, "account_id": str | null }`

---

## 4. 前端交互设计

1. **消息级「分叉会话」按钮**（`web/src/components/work-activity-feed.tsx`、`work-conversation.tsx`、`pages/work.tsx`）：
   - 仅在管家视图且传入 `onForkFromMessage` 时，在非流式 `user` / `assistant` 消息行展示悬停/聚焦可见的轻量「分叉会话」按钮。
   - 点击后调用 `operator_chat.fork_session`，成功后直接跳转至 `#work/manager/<managerId>/session/<newSessionId>` 并刷新侧边会话列表。
2. **账号池「+ OAuth 登录新账号」内联引导盒**（`web/src/components/provider-login-pool.tsx`）：
   - 在 Provider 账号池头部新增 `+ OAuth 登录新账号` 按钮。
   - 启动后展示内联状态框，呈现可点击/可复制的授权链接，并每 1.5s 轮询 `provider_pool.oauth_poll`；导入完成后自动刷新账号列表并给出状态提示。
3. **输入框底部会话级账号选择器**（`web/src/components/composer-profile-pill.tsx`）：
   - 当当前生效的 Agent Profile 所属运行时/Provider 存在池内账号时，在模型胶囊旁展示紧凑的账号选择胶囊（默认「自动轮转」，可切换至指定池内账号）。
   - 切换时调用 `provider_pool.pin_session_account`，刷新/切换会话时调用 `provider_pool.get_session_account` 回显当前固定状态；无池内账号时完全隐藏。
4. **工作区终端「接管原生 CLI」按钮**（`web/src/components/work-terminal-drawer.tsx`、`pages/work.tsx`）：
   - `WorkTerminalDrawer` 新增可选 `resumeCommand?: string | null` 属性。
   - `WorkPage` 根据当前任务/子智能体最新一次运行记录的运行时类型与 `session_id` 推导安全命令（如 `claude --resume <sid>`、`codex resume <sid>`、`agy`），对 `session_id` 做严格白名单字符校验防命令注入。
   - 当 `resumeCommand` 存在时，终端抽屉头部展示「接管原生 CLI」按钮；点击后若 PTY 未就绪或已退出则先启动/重启 PTY，就绪后写入 `${resumeCommand}\r`。

---

## 5. 边界、异常与验收

- **边界与兜底**：
  - OAuth 登录超时（默认 300s）或子进程异常退出：任务状态置为 `failed` 并记录安全错误信息，强制终止子进程并删除临时目录。
  - 分叉空会话：合法，创建新会话并返回 `copied_count: 0`。
  - 归属其他管家的源会话：沿用 `_thread_owner_elsewhere` 拒绝并返回 `409`。
  - 会话固定账号被删除或降级：选号时自动回退到同池其他健康账号。
  - 移动端只读设备：所有新增写接口均被 `mobile_auth.is_read_only_allowed` 拒绝。
- **自动化验证**：
  - 后端单测覆盖会话分叉（含按行 ID 与 `message_id` 截断、上限 200 条、顺序/角色保留、舰队管家分叉）、隔离 OAuth 启动/轮询/自动导入/失败清理、会话固定优先选号与冷却/签出自动回退、API schema / operation level / async I/O / wait_for 棘轮检查。
  - 前端单测覆盖消息悬停「分叉会话」触发与跳转、账号池 OAuth 启动与轮询导入、输入框账号固定切换、`WorkTerminalDrawer` 一键「接管原生 CLI」写入 PTY。
