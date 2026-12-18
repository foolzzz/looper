# 亚秒级 SSE 实时流式推送、进程内 HTTP MCP 与 Option-A 空白预热池技术方案（ERD）

- **状态**：实施中（Wave A Runtime 基础能力落地，Wave B/C/D 分波推进）
- **目标**：消除端到端交互链路的冷启动、轮询延迟与高频热路径开销，将 Manager 与 Live Worker 的首字响应与中间态观测（思考增量、工具启停、插话纠偏）压缩至亚秒级。

## 1. 背景与目标

现有链路存在四类主要延迟与开销来源：

1. **实时流式吞吐受限**：ACP 驻留会话（`AcpResidentTurn`）在单段思考内仅上报首个 `thinking_delta`、丢弃后续思考分片；工具调用需等待 `rawInput` 完整才刷新 `tool_use`；Codex `app-server` 驻留会话未透出增量 `delta`；各端（Web/Desktop/iOS）对 Live Worker 事件和状态仍存在轮询延迟。
2. **MCP 传输启动开销**：通过独立子进程或 stdio 桥接挂载平台 MCP 工具在会话建立阶段引入额外进程启动与握手耗时。
3. **进程冷启动瓶颈**：新建会话或并发 Live Worker 冷启动 ACP 进程需经历进程拉起与 `initialize` 握手；旧版按完整 `spec_fingerprint` 绑定的预热池命中率受限于 `cwd`/`model`/`prompt_file`/`mcp_servers` 变动。
4. **System Prompt 重复注入与 Manager 热路径冗余**：缺乏原生系统提示词透传时首轮需将整段静态契约拼入 User Prompt；同任务续跑 Worker 需重建上下文；Manager 热回合仍有若干可并行/缓存的准备开销。

本方案分四波（Waves A–D）协同交付六项核心能力，Wave A 聚焦运行时层（`looper/agents/runtimes/`）的协议与池化契约。

## 2. 核心架构设计

### 2.1 亚秒级实时流式事件与轮询替换

在运行时层统一解锁全量细粒度流式事件，供服务端 SSE 广播器直推所有客户端，替换周期性轮询：

| 规范事件 `kind` | 触发时机 | `text` / `meta` 契约 | 覆盖运行时 |
| --- | --- | --- | --- |
| `thinking_delta` | 每个非空思考/推理分片到达时立即发射（取消首片后丢弃限制） | `text`: 增量思考文本；`meta`: `{"raw_type": ...}` | `AgyLiveSession` / `AcpResidentSession`, `ClaudeLiveSession`, `CodexLiveSession` |
| `assistant_delta` | 每个非空正文输出分片到达时立即发射 | `text`: 增量回复文本；`meta`: `{"raw_type": ...}` | 全部三类 Live Session |
| `tool_start` | 工具调用启动即发射（ACP 在 `tool_call` 到达时、甚至 `rawInput` 未完整前即刻发射 `tool_call_start`，按 `tool_use_id` 去重） | `text`: 展示标签；`meta`: `{"tool_use_id", "name", "label"}` | 全部三类 Live Session |
| `tool_end` | 工具返回 `tool_result` 终态时发射 | `text`: 工具输出文本；`meta`: `{"tool_use_id", "name", "is_error"}` | 全部三类 Live Session |
| `steer` | 运行中插话纠偏被运行时确认接收（`DeliveryResult.ACCEPTED`）时立即发射 | `text`: 纠偏内容；`meta`: `{"runtime", "delivery": "accepted"}` | 全部三类 Live Session |

- **双签名向后兼容**：`LiveChatSession.run_turn(prompt, on_event)` 同时兼容新版三参回调 `on_event(kind, text, meta)` 与既有单参回调 `on_event(event_dict)`，并导出 `extract_canonical_events(event, state=...)` 作为唯一规范化来源。
- **轮询替换（Waves B–D）**：服务端通过 SSE 通道推送上述细粒度事件与任务/Worker 状态增量；Web/Desktop/iOS 客户端订阅 SSE 并以断线重连 + 游标补齐替代短周期轮询。

### 2.2 进程内 HTTP MCP

- 服务端将平台工具（Room 协作、Worker 汇报、任务控制）以进程内 HTTP MCP 端点暴露，免去每会话拉起独立 stdio MCP 桥接进程。
- 运行时侧 `agy.acp_mcp_servers` 标准化生成 ACP `McpServer` HTTP 条目：
  ```json
  {
    "type": "http",
    "name": "looper",
    "url": "http://127.0.0.1:<port>/mcp",
    "headers": [{"name": "Authorization", "value": "Bearer <token>"}]
  }
  ```
  兼容 `type` 为 `http` / `streamable-http` / `streamable_http` 及 `dict` / ACP `list` 两种 `headers` 输入形态，并已在真实 ACP 服务端探活验证 `session/new` 正常接受。

### 2.3 Option-A 进程隔离空白预热池（`WarmAcpPool`）

严格遵循 **Option-A 隔离策略**：每个会话 / Live Worker 独占一个独立 ACP 进程（1 进程 = 1 会话，禁止跨会话共享同一进程）。

- **通用键 `WarmProcessKey`（frozen, hashable）**：
  ```python
  WarmProcessKey(
      runtime_name: str,
      executable: str,
      base_argv: tuple[str, ...],
      account_key: str,
      permission_mode: str,
  )
  ```
  显式排除 `cwd`、`prompt_file`、`mcp_servers`、`model` 等会话级字段；`agy.warm_process_key(...)` 自动剥离 `--gemini-dir`、`--log-file`、`--prompt-file`、`--model`、`--mcp-config`、`--add-dir`、`--resume` 等会话参数，保留可执行文件、权限/定制开关与账号标识。
- **两阶段生命周期**：
  1. `prime_initialized(key, command=..., env=..., cwd=...)`：后台拉起进程并**仅执行 `initialize`**（不调用 `session/new`），缓存 `(process, reader, writer, capabilities, created_at)` 至有界池（默认 `max_total = 4`，支持空闲 TTL 淘汰与退出全量回收）。
  2. `adopt_initialized(key)`：在单个同步扫描中原子弹出一个存活且未过期的空白进程（校验 `process.returncode is None` 及管道健康），0ms 返回给调用方，同时异步触发同 `key` 的后台补池（去重 + 指数退避）。
  3. `AcpResidentSession._ensure()` 领养后直接跳过 `spawn` 与 `initialize`，复用缓存的 `agentCapabilities` 直接进入 `session/new`（或 `session/load`）传入当前会话专属的 `cwd`、`mcpServers` 与系统提示词。
- **可观测指标**：池暴露 `hits`、`misses`、`primed`、`evicted`、`in_flight` 及 `metrics()` 快照，支持命中率监控与告警。
- **向后兼容**：保留既有 `spec_fingerprint` / `acquire` / `prime_in_background` 完整兼容旧调用方。

### 2.4 静/动态 System Prompt 拆分与同任务 Worker 续跑

- **ACP 原生 System Prompt 注入**：
  - 在 `initialize` 阶段检测并缓存 `agentCapabilities._meta.antigravity.systemPrompt.append == True`。
  - 仅在 `session/new` 时，异步 off-loop（`file_io.read_bytes`）读取静态 `prompt_file`，干净合并写入 `params["_meta"]["antigravity"]["systemPrompt"]["append"]`。
  - 一旦通过原生 `_meta` 注入成功，首轮 `_build_prompt_parts()` 仅发送动态用户消息，不再将整段静态契约重复拼入 Turn 1 User Prompt；当运行时未声明该能力时自动回退至 Turn 1 拼接。
  - 在 `session/load` / `session/resume` 路径严格不重发 `_meta.antigravity.systemPrompt`，与运行时语义保持一致并最大化 KV Cache 复用。
- **同任务 Worker 续跑（Wave B）**：同一任务复用已有 Worker 会话时，通过 `<assignment_update>` 增量块传递变更后的任务指令与范围，避免重复推送静态角色契约、保持前缀缓存高命中率。

### 2.5 Manager 热回合四刀快速路径（Wave B）

针对 Manager 已驻留会话的常规热回合，服务端按四刀消减非必要串行等待：
1. **并发化只读上下文装配**：将独立的状态查询与提示词片段装配并发执行，避免串行 I/O 累加。
2. **跳过未变更的静态契约与工具配置重写**：基于内容签名复用已落盘的静态系统提示词与 HTTP MCP 配置，消除热回合磁盘抖动。
3. **非阻塞事件落盘与广播解耦**：流式增量事件（`thinking_delta`、`assistant_delta`、`tool_start`、`tool_end`）先进入内存 SSE 扇出队列，异步批量持久化，不阻塞首字发出。
4. **预热池与会话健康状态快速校验**：热会话存活时零探针直派 `session/prompt`；需重建时直接 0ms 领养 Option-A 空白预热进程。

## 3. 边界条件、可靠性与安全兜底

- **零同步阻塞 I/O**：所有异步路径的文件读取统一经由 `file_io` 专用线程池或 `asyncio.to_thread`，受 `test_async_file_io_ratchet.py` 静态门禁约束。
- **RFC 0001 合规**：运行时层与预热池绝不硬编码模型或运行时名称，所有模型解析仍经由已注册的 `AgentProfile` 与 `Launch`。
- **零僵尸进程与 FD 泄漏**：预热进程在淘汰、超时、异常、用户取消或池关闭时均通过 `proc_tree.end` 回收整个进程树并取消 stderr 读取协程；被会话领养的进程由 `AcpResidentSession._end_process()` 接管全生命周期清理。
- **失败退避与降级**：后台补池失败按指数退避防止空转；预热池未命中时透明降级为冷启动；不支持原生 `systemPrompt.append` 的 ACP 服务端透明回退至 Turn 1 注入。

## 4. 验收与可观测性

- **单元测试**：覆盖 `AcpResidentTurn` 全量 `thinking_delta` 与即时 `tool_call_start`、原生 `_meta.antigravity.systemPrompt.append` 与 `session/load` 不重发、Option-A 空白预热池原子领养/进程隔离/补池/LRU 与 TTL 淘汰/指标统计，以及 Claude/Agy/Codex 三端 `LiveChatSession` 规范事件流。
- **真实协议探针**：在隔离临时目录下实测 ACP 服务端对 `initialize` 能力声明、`session/new` 携带 `_meta.antigravity.systemPrompt.append` 与 `type="http"` `mcpServers` 的完整往返。
- **核心监控指标**：`warm_pool.hits / misses / primed / evicted / in_flight`、首字延迟（TTFT）、首次 `thinking_delta` 与 `tool_start` 延迟、KV Cache 命中率。
