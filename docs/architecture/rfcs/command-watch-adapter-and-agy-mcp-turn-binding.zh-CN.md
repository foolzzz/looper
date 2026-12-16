# ERD: 通用外部命令 EntityWatch 适配器与 ACP `call_mcp_tool` 回合绑定修复

- **状态**：已定稿，进入实现
- **范围**：
  - Part A（ACP `call_mcp_tool` 回合绑定修复）：`looper/agents/tiers/manager.py`、`looper/agents/mid_turn_input.py`、`looper/agents/runtimes/acp_resident.py`
  - Part B（通用外部命令 Watch 适配器）：`looper/agents/entity_watch_poller.py`、`looper/agents/serve.py`
  - 测试与变更日志：`tests/test_acp_resident.py`、`tests/test_entity_watch_poller.py`、`tests/test_manager_turn_binding.py`、`tests/test_command_watch_adapter.py`、`changes/w11-command-watch-and-agy-mcp.md`

## 1. 背景与目标

### Part A：ACP 懒加载 MCP 工具调用触发 `not_this_turn`

当 Manager 运行在支持懒加载 MCP 工具的 ACP 常驻运行时时，模型通过包装工具 `call_mcp_tool` 调用 Looper 平台工具，其参数形如：

```json
{"ServerName": "looper", "ToolName": "looper_task_create", "Arguments": {"title": "..."}}
```

（或小写蛇形键 `server_name` / `tool_name` / `arguments`，且 `Arguments` 可能为字典或 JSON 字符串）。当前存在两处断点导致写操作被 `ManagerOps` 以 `not_this_turn` 拒绝：

1. `looper/agents/tiers/manager.py` 的 `_looper_call()` 仅处理了 `use_tool` 及 `mcp__looper__` / `looper__` 前缀，未解包 `call_mcp_tool`，导致回合绑定账本记录的工具名为 `call_mcp_tool` 而非真实的 `looper_*` 工具与参数。
2. `looper/agents/runtimes/acp_resident.py` 的 `AcpResidentTurn.feed()` 仅在首次收到 `tool_call` 时发出一次 `tool_use` 事件。若初始 `tool_call` 中 `rawInput` 缺失或为空对象 `{}`、参数在后续 `tool_call_update` 中补齐，则补齐后的 `rawInput` 被忽略，账本拿不到完整参数。

**目标**：
- `_looper_call()` 统一支持 `call_mcp_tool` 解包（严格过滤非 `looper` MCP 服务调用，返回 `None`），并确保 `manager.py` 与 `mid_turn_input.py` 复用完全一致的解包与跳过逻辑。
- `AcpResidentTurn` 在初始 `tool_call` 缺少有效 `rawInput` 时延后发出 `tool_use`，待后续同 `toolCallId` 的 `tool_call_update` 补齐 `rawInput`（或进入终态 `completed`/`failed`、或回合 `finish()`）时发出且仅发出一次；若初始 `tool_call` 已携带非空 `rawInput`，保持立即发出且绝不重复发射。

### Part B：通用运维可配置 `CommandEntityWatchAdapter`

`EntityWatchPoller` 目前仅内置了 GitHub PR 轮询逻辑（`pull_request` / `github_pr`）。实际运维中常需要监控其他外部实体（如自定义变更单、工单、部署流水线等），但公开仓库不得硬编码任何私有或内部平台工具名。

**目标**：
- 在 `looper/agents/entity_watch_poller.py` 抽象标准 `EntityWatchAdapter` 协议与归一化快照结构 `EntityWatchSnapshot`。
- 实现完全公开安全、与平台无关的 `CommandEntityWatchAdapter`：
  - 通过 `asyncio.create_subprocess_exec` 直接执行运维配置的 `argv`（严禁 `shell=True`），全程使用 `asyncio.timeout(...)` 限制超时（严禁 `asyncio.wait_for`）；
  - 以非敏感最小环境变量白名单、`LOOPER_WATCH_*` 上下文环境变量、安全单次模板参数替换及可选 stdin JSON 传递监控目标上下文；
  - 将 stdout 结构化 JSON 解析为 `EntityWatchSnapshot`，对非零退出、超时、输出超限或非法 JSON 抛出明确类型异常；
  - 无缝接入 `EntityWatchPoller` 既有能力：`3m → 1h` 有界指数退避、`HUMAN_TAKEOVER_PAUSED` 人工接管自动暂停、3 次连续失败熔断（`WatchState.CIRCUIT_BROKEN` + `escalate_to_gate`）、以及基于 `last_fingerprint` 的 `409` 漂移门禁。
- 提供 `CommandWatchAdapterConfig`、工厂函数与环境变量加载器 `LOOPER_ENTITY_WATCH_ADAPTERS`，使运维无需改动源码即可挂载外部命令适配器。

## 2. 方案对比与权衡

### Part A：`tool_call` 延迟发射 vs 二次发射

| 方案 | 优点 | 缺点 |
| --- | --- | --- |
| **方案 1（推荐）：空 `rawInput` 暂存，参数到达或终态时单次发射** | 每个 `toolCallId` 仅发射一次 `tool_use`；`self.responses` 计数准确；不污染 UI 轨迹与回合账本；`completed`/`failed`/`finish()` 兜底确保零参工具不丢失 | 需在 `AcpResidentTurn` 维护 `_pending_tools` 字典合并字段 |
| 方案 2：初始空发射 + 补齐时二次发射 | 实现略短 | 同一 `toolCallId` 会产生两条 `tool_use`，破坏前端卡片、`responses` 计数和 `tool_use`/`tool_result` 一一对应 |

**决策**：采用方案 1。

### Part B：命令适配器接口形态

| 方案 | 优点 | 缺点 |
| --- | --- | --- |
| **方案 1（推荐）：`EntityWatchAdapter` Protocol + `EntityWatchSnapshot` + `CommandEntityWatchAdapter` + 工厂配置** | 类型清晰、完全向后兼容既有 `fetcher=` 与 GitHub PR 路径、易于单测和扩展多种实体类型、零外部私有依赖 | 需在 `entity_watch_poller.py` 提炼统一快照归一化逻辑 |
| 方案 2：直接在 `poll_watch_once` 里特判 `command` 字典 | 改动行数略少 | 耦合重、不易复用协议测试与类型约束 |

**决策**：采用方案 1。

## 3. 接口与数据结构设计

### 3.1 `_looper_call(name: Any, raw: Any) -> tuple[str, dict[str, Any]] | None`

- 输入：`tool_use` 的 `name` 与 `input`。
- 当 `name == "call_mcp_tool"`：
  1. 提取 `server = ServerName or server_name`、`tool = ToolName or tool_name`。
  2. 若 `server` 为非字符串，或显式非空且 `server != "looper"`（如 `"obs"`），直接返回 `None`。
  3. 若 `tool` 非非空字符串，返回 `None`。
  4. 若未显式提供 `server`，仅当 `tool` 以 `"looper_"`、`"mcp__looper__"` 或 `"looper__"` 开头时允许解包，否则返回 `None`。
  5. 剥离 `_LOOPER_TOOL_PREFIXES`（`mcp__looper__`、`looper__`）；若剥离后为空返回 `None`。
  6. 提取 `Arguments` / `arguments`：支持 `Mapping` 或 JSON 字符串；非法 JSON 或非对象 JSON 安全回退为 `{}`，不抛异常。
- 其他工具名保持既有行为（支持 `use_tool` 解包与前缀剥离，普通工具返回 `(name, arguments)`）。
- `manager.py` 与 `mid_turn_input.py` 调用处检查 `if unwrapped is None: continue`。

### 3.2 `AcpResidentTurn` 延迟 `rawInput` 状态机

- 新增 `_pending_tools: dict[str, dict[str, Any]]` 记录尚未发出 `tool_use` 的 `toolCallId`。
- 辅助函数 `_has_raw_input(update)` 判断 `rawInput` 是否存在且非空（非 `None`、非空 `Mapping`、非空白字符串）。
- `_merge_tool_update(prior, update)` 合并同名 `toolCallId` 的元数据（不以空值覆盖已有非空 `name`/`title`/`kind`）。
- `_tool_call` 工具名解析顺序为 `name` → `title` → `kind` → `f"{runtime_name} tool"`。
- `feed()` 收到 `tool_call` / `tool_call_update`：
  - 若 `ident in self._tools`：不再发出 `tool_use`，仅在终态 `completed`/`failed` 时发出 `tool_result`。
  - 若 `ident not in self._tools`：合并字段；仅当 `_has_raw_input(merged)` 为真或 `status in {"completed", "failed"}` 时正式发射 `tool_use`（移出 `_pending_tools`、加入 `_tools`、`responses += 1`），否则暂存于 `_pending_tools`。
- `finish()` 在最终 `_flush()` 前兜底发射残留的 `_pending_tools`，保证未收到 `completed` 的工具调用不静默丢失。

### 3.3 `EntityWatchAdapter` 与 `CommandEntityWatchAdapter`

- **异常类型**：
  - `WatchAdapterError(RuntimeError)`（`code: str`）
  - `CommandWatchConfigError(ValueError)`
  - `CommandWatchTimeoutError(WatchAdapterError)`（`code = "command_timeout"`）
  - `CommandWatchExecutionError(WatchAdapterError)`（`code = "command_exit_error"`，携带 `returncode`、`stderr_excerpt`）
  - `CommandWatchOutputError(WatchAdapterError)`（`code = "invalid_json_output"`）
- **归一化快照 `EntityWatchSnapshot`**：
  - 字段：`state`、`fingerprint`、`failing_checks`、`comments`、`latest_actor`、`latest_actor_is_bot`、`human_takeover`、`source_kind`、`source_ref`、`subject_key`、`check_actor`、`resolved`、`extra`。
  - `EntityWatchSnapshot.from_mapping(...)` 同时兼容通用精简 JSON 协议与 GitHub PR JSON 字段。
- **协议 `EntityWatchAdapter(Protocol)`**：
  - `supports(self, watch: EntityWatch) -> bool`
  - `async def fetch_snapshot(self, watch: EntityWatch) -> EntityWatchSnapshot`
- **命令适配器 `CommandEntityWatchAdapter`**：
  - 构造校验：`entity_kinds` 非空、`argv` 非空字符串序列、`timeout_seconds > 0`、`source_kind` 合法、环境键无 NUL 字节。
  - 参数模板占位符：`{watch_id}`、`{manager_id}`、`{entity_kind}`、`{entity_ref}`、`{state}`、`{last_fingerprint}`（单次正则替换，避免二次展开与 shell 注入）。
  - 环境变量：仅透传安全白名单基础变量（`PATH`/`HOME`/代理/CA 等 + 显式配置 `env_passthrough`）+ `LOOPER_WATCH_*` 上下文变量 + 显式 `extra_env`。
  - 执行：`asyncio.create_subprocess_exec(*resolved_argv, ...)` + `async with asyncio.timeout(timeout_seconds)`；超时后 `kill()` 并带超时 `wait()` 回收子进程防止僵尸进程；stdout 大小上限 1 MiB；stderr 经 `log_redaction.redact` 脱敏截断。
- **配置与工厂**：
  - `CommandWatchAdapterConfig.from_mapping(raw)` & `.build()`
  - `build_command_watch_adapters(configs)`
  - `load_command_watch_adapters_from_env(env=None, *, var_name="LOOPER_ENTITY_WATCH_ADAPTERS")`
  - `EntityWatchPoller(..., adapters=...)` 与 `EntityWatchPoller.from_env()`（在 `serve.py` 中启用）。

## 4. 核心流程

```text
ACP stream: tool_call(id=c1, name="call_mcp_tool", rawInput={})
  └─▶ AcpResidentTurn._pending_tools["c1"] = merged (暂不发射)
ACP stream: tool_call_update(id=c1, rawInput={"ServerName":"looper","ToolName":"looper_task_create","Arguments":{...}})
  └─▶ 发射单次 tool_use(id=c1, name="call_mcp_tool", input={...})
  └─▶ Manager._looper_call() 解包 -> ("looper_task_create", {...})
  └─▶ ManagerOps.expect(binding, "looper_task_create", {...}, call_id="c1")
  └─▶ MCP bridge 调用 looper_task_create({...}) -> 命中账本，不再报 not_this_turn

EntityWatchPoller.poll_now()
  └─▶ poll_watch_once(watch, adapters=...)
        ├─ 匹配 CommandEntityWatchAdapter.supports(watch)
        ├─ await adapter.fetch_snapshot(watch)
        │    ├─ 成功 -> EntityWatchSnapshot
        │    │    ├─ terminal -> RESOLVED
        │    │    ├─ human takeover -> HUMAN_TAKEOVER_PAUSED
        │    │    ├─ changed -> 重置 180s + 更新 last_fingerprint + 派发 InboundEvent
        │    │    └─ unchanged -> 指数退避 180->360->...->3600s
        │    └─ WatchAdapterError (timeout / exit!=0 / invalid json)
        │         └─ transition_watch(..., increment_attempt=True, reason=exc.code)
        │              ├─ attempt < max_attempts -> 保持原态 + 指数退避 + last_poll_error
        │              └─ attempt >= max_attempts -> CIRCUIT_BROKEN + escalate_to_gate + 清除调度
        └─ 后续操作执行前调用 verify_action_fingerprint() -> 指纹变化即触发 409 FingerprintDriftError
```

## 5. 边界条件与异常兜底

1. **非 Looper MCP 工具**：`call_mcp_tool` 指向 `ServerName="obs"` 等其他服务时 `_looper_call` 返回 `None`，不写入 `ManagerOps` 账本。
2. **畸形 JSON 参数**：`call_mcp_tool` 的 `Arguments` 为损坏 JSON 字符串或数组时回退为空字典 `{}`，不抛异常中断事件流。
3. **重复 `rawInput` 更新**：同一 `toolCallId` 首次已发射后，后续任意 `tool_call_update` 即使再次携带 `rawInput` 也不重复发射 `tool_use`。
4. **子进程超时与僵尸回收**：命令超时立即 `kill()` 并有界等待回收；输出超过上限直接报错拒绝解析。
5. **凭据隔离**：命令适配器默认不透传完整 `os.environ`，避免把服务凭据、数据库 URL 或其他 Token 泄露给外部脚本；stderr 错误摘要经过脱敏后写入日志与元数据。
6. **无同步文件 I/O / 无 `asyncio.wait_for`**：全部新增异步路径使用 `asyncio.create_subprocess_exec` 与 `asyncio.timeout`，通过仓库既有 ratchet 门禁。

## 6. 验收与可观测性

- **可观测性**：命令执行失败/超时/熔断均写入结构化日志（`looper.agents.entity_watch_poller`）与 `watch.metadata["last_poll_error"]`，熔断后标记 `metadata["circuit_breaker_tripped"] = True`、`metadata["escalate_to_gate"] = True`。
- **自动化测试覆盖**：
  - `_looper_call`：`call_mcp_tool` PascalCase/snake_case、dict/JSON 字符串、`mcp__looper__` 与 `looper_` 前缀、非 looper 服务返回 `None`、畸形 JSON 安全兜底、端到端回合绑定放行；
  - `AcpResidentTurn`：延迟 `rawInput` 单次发射、已有 `rawInput` 不重复发射、零参完成兜底；
  - `CommandEntityWatchAdapter`：合法 JSON 快照、模板/stdin/env 上下文传递与环境变量隔离、非零退出、超时回收、非法 JSON、`EntityWatchPoller` 退避与 3 次失败自动熔断、`HUMAN_TAKEOVER_PAUSED`、以及 `409` 指纹漂移门禁联动；
  - 回归门禁：`test_acp_resident.py`、`test_entity_watch_poller.py`、`test_async_file_io_ratchet.py`、`test_asyncio_wait_for_ratchet.py`、`test_manager_turn_binding.py`、`test_mid_turn_input.py`、`test_changelog_fragment_check.py`。
