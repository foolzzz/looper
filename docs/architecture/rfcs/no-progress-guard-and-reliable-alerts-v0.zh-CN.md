# RFC：Worker 无进展循环熔断与可靠有界外发告警重试队列 v0

- **状态：** 实现中
- **范围：**
  1. **Worker 无进展循环熔断器（`no_progress_loop`）**：实时检测 Worker 工具流中的连续重复调用与连续同质报错，达到阈值即干净终止失控进程并记录结构化元数据，避免浪费 Profile fallback 与额外 token/预算。
  2. **可靠有界外发告警重试队列（`outbound_alert_retries`）**：为渠道故障告警、恢复通知及调度告警提供持久化去重、有界容量（最多 500 条活跃 `pending`）、指数退避重试与恢复摘要补发/取代语义。
- **相关文档：** [Agent 系统架构](../agent-system.md)、[任务引擎可靠性 RFC](engine-reliability-v0.zh-CN.md)。

---

## 1. 背景与目标

### 1.1 Worker 确定性死循环问题
当 Worker 在缺少权限、路径错误、环境依赖缺失或外部命令持续报错的场景下执行时，模型可能陷入以下两类无进展循环：
- **相同工具参数空转**：连续多次以完全相同的工具名和参数调用同一工具（如反复执行同一只读命令或查询）。
- **同质错误空转**：虽然微调了调用参数或夹杂只读工具，但连续多次工具返回完全一致的报错信息，且期间没有任何文件写入或新的有效命令进展。

此前这类循环只能等到运行超时或预算耗尽才被动结束，期间不仅白白消耗预算，还可能被上游触发不必要的重试。

### 1.2 外发告警静默丢失问题
渠道故障监控（`down_alerts.Monitor`）等路径在发送告警或恢复通知时，若目标渠道瞬时超时、返回拒绝或抛出传输异常，此前仅记录一条 warning 日志即丢弃，导致：
- 故障告警在备用渠道短暂抖动时静默丢失；
- 故障恢复通知发送时，操作者不知道此前曾发生过未送达的故障告警；
- 若盲目重试又缺少去重与容量上限，则可能产生告警风暴或无限表膨胀。

### 1.3 设计目标
1. **低侵入、低误杀**：仅在确定性连续无进展时触发熔断；任何成功的文件变更工具（`Edit`、`Write`、`NotebookEdit`、`apply_patch`）或改变调用签名且无报错的 shell 命令立即重置停滞计数。
2. **结构化终态且不浪费 fallback**：触发熔断时调用 `handle.end()` 干净回收进程树，返回 `failure="no_progress_loop"` 并在运行记录写入 `metadata.no_progress = {reason, signature, count, summary}`，明确抑制 Profile fallback。
3. **可靠有界重试**：新增 PostgreSQL 迁移 `2700`（`outbound_alert_retries`），支持 `dedupe_key` 唯一去重、活跃 `pending` 上限 500 行（超出时淘汰最旧 pending 行并标为 `expired`）、指数退避 `(15, 60, 240, 600, 1800)` 秒以及最大尝试次数过期。
4. **恢复合并摘要与取代**：发送 `alert_kind == "recovery"` 通知前检查同一 `(source_kind, source_id)` 是否仍有未送达的 `pending` 告警；若有，则自动前置 `[补发此前未送达告警摘要] <clipped_summary>\n\n`，投递成功后将对应旧告警标记为 `superseded`，避免过期告警滞后补发。
5. **无数据库优雅降级**：数据库池未初始化（`PoolNotInitializedError`）或被隔离（`PoolFencedError`）时退回直发并记录告警日志，不破坏无库单测与控制面主流程。

---

## 2. 方案对比与决策

| 维度 | 候选方案 A（内存队列 + 静态规则） | 候选方案 B（事件流状态机 + PG 持久化有界队列，推荐） |
|---|---|---|
| 重启持久化 | 进程重启即丢失未送达告警 | 持久化在 `outbound_alert_retries`，重启后可继续排空 |
| 去重与取代 | 多实例或重启后易重复发送 | `dedupe_key UNIQUE` + `(source_kind, source_id, state)` 索引保障幂等与取代 |
| 容量保护 | 依赖进程内存回收 | 入队事务内强制限制活跃 `pending <= 500`，超出自动淘汰最旧记录 |
| 熔断准确性 | 简单按总工具调用次数限流，易误杀长任务 | 按连续相同调用签名与连续相同报错哈希检测，真实进展立即清零 |

**结论**：采用方案 B。

---

## 3. 核心设计

### 3.1 Worker 无进展循环检测（`looper/agents/no_progress.py`）

- **核心类**：`NoProgressDetector(max_identical_calls: int = 8, max_identical_errors: int = 10)`
- **返回结构**：`NoProgressTripped(reason, signature, count, summary)`
  - `reason` 取值：`"identical_tool_calls"` 或 `"identical_tool_errors"`。
- **签名计算**：
  - 工具调用签名：`(normalized_tool_name, sha256(canonical_json(tool_input))[:16])`；JSON 规范化使用 `sort_keys=True, separators=(",", ":"), ensure_ascii=False`。
  - 错误输出哈希：对工具报错文本做空白归一与截断（最多 2000 字符）后取 `sha256[:16]`；若报错文本为空则绑定工具名生成稳定签名。
- **重置规则**：
  - 成功的文件变更工具（`Edit`、`Write`、`NotebookEdit`、`apply_patch`，大小写不敏感）`is_error == False` 时，重置调用停滞计数与报错停滞计数。
  - 成功的 shell 工具（`Bash`、`shell`、`run_command`、`exec_command`、`terminal`）在调用签名相对上一次发生变化且 `is_error == False` 时，重置报错停滞计数（保留当前调用签名计数为 1，从而仍能捕获连续 8 次重复同一成功 shell 命令的空转）。
  - 只读工具（如 `Read`、`Grep`、`Glob`）即使返回非报错也不重置连续报错计数。
- **Worker 集成（`looper/agents/tiers/worker.py`）**：
  - 在 `WorkerPool._consume_once` 的 `_read_stream()` 中监听 `assistant` 的 `tool_use` 块与 `user` 的 `tool_result` 块（通过 `tool_use_id -> tool_name` 映射关联工具名）。
  - 触发时抛出内部 `_NoProgressLoopError`，统一走异常收尾路径：关闭输入并调用 `handle.end()`、设置 `ctx.fallback_reason = None`、写入 `recorder.annotate({"no_progress": ...})` 与任务活动流错误记录，返回 `{"status": "failed", "failure": "no_progress_loop", "no_progress": ...}`。
  - 在 `WorkerPool._execute` 中命中 `failure == "no_progress_loop"` 时立即退出循环，不进入 rework resume、账号池切换或 Profile fallback。

### 3.2 数据库迁移 `2700`（`looper/db/migrations/reliable_alert_queue.py`）

- 迁移名：`reliable_alert_queue`，顺序：`order = pending_order = 2700`。
- 表结构 `outbound_alert_retries`：

| 字段 | 类型与约束 | 说明 |
|---|---|---|
| `retry_id` | `TEXT PRIMARY KEY` | 重试记录唯一 ID |
| `source_kind` | `TEXT NOT NULL` | 来源分类（如 `channel_down`、`schedule`） |
| `source_id` | `TEXT NOT NULL` | 来源实体 ID（如渠道 ID、定时任务 ID） |
| `alert_kind` | `TEXT NOT NULL CHECK (alert_kind IN ('alert', 'recovery', 'run_notice'))` | 通知类型 |
| `dedupe_key` | `TEXT NOT NULL UNIQUE` | 幂等去重键 |
| `channel_id` | `TEXT NOT NULL` | 目标投递渠道 |
| `chat_id` | `TEXT NOT NULL` | 目标会话/操作者 ID |
| `message_text` | `TEXT NOT NULL` | 待发送正文 |
| `attempt_count` | `INTEGER NOT NULL DEFAULT 0` | 已执行重试次数 |
| `max_attempts` | `INTEGER NOT NULL DEFAULT 5` | 最大重试次数 |
| `next_retry_at` | `TIMESTAMPTZ NOT NULL` | 下次允许重试时刻 |
| `state` | `TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'delivered', 'superseded', 'expired'))` | 状态机 |
| `last_error` | `TEXT NOT NULL DEFAULT ''` | 最近一次失败原因 |
| `created_at` / `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 创建与更新时间 |

- 索引：
  - `idx_outbound_alert_retries_due ON outbound_alert_retries (state, next_retry_at)`
  - `idx_outbound_alert_retries_source ON outbound_alert_retries (source_kind, source_id, state)`

### 3.3 队列存储与投递逻辑

- **存储层（`looper/db/alert_retries.py`）**：
  - `enqueue_or_dedupe`：基于 `dedupe_key` 幂等入队或更新错误信息，并在同一事务内校验活跃 `pending` 数量不超过 `500`，超出部分按 `created_at ASC, retry_id ASC` 淘汰为 `expired`。
  - `list_due`：按 `next_retry_at ASC, created_at ASC` 拉取到期 `pending` 记录，支持按 `source_kind` 过滤。
  - `list_pending_alerts`：查询指定 `(source_kind, source_id)` 的未送达 `alert` 记录。
  - `mark_delivered`、`mark_retry_failed`、`supersede_pending_alerts`、`prune_old`。
- **投递与排空层（`looper/agents/channels/reliable_alerts.py`）**：
  - 退避序列：`BACKOFF_SECONDS = (15, 60, 240, 600, 1800)`。
  - `deliver_with_retry_queue`：
    - 若 `alert_kind == "recovery"`，先查 `(source_kind, source_id)` 下的 `pending` `alert`；存在时构造截断摘要并前置 `[补发此前未送达告警摘要] <clipped_summary>\n\n`。
    - 尝试调用 `send_fn`；成功则将涉及的旧告警标记为 `superseded`；失败或抛异常时入队 `outbound_alert_retries`，`attempt_count=0`、`next_retry_at = now + 15s`。
  - `drain_due_retries`：
    - 拉取到期 `pending` 记录逐条重试；成功标 `delivered`（若是 `recovery` 同时 `supersede_pending_alerts`）；失败时递增 `attempt_count`，达到 `max_attempts` 标 `expired`，否则按 `BACKOFF_SECONDS[attempt_count]` 计算下一次 `next_retry_at`。
  - `ReliableAlertQueue`：面向 `down_alerts.Monitor` 与 `Scheduler` 的轻量封装，内部统一使用 `asyncio.timeout(...)`（绝不使用 `asyncio.wait_for`）。

---

## 4. 边界与异常兜底

1. **数据库未初始化 / 控制面被隔离**：捕获 `PoolNotInitializedError` 与 `PoolFencedError`，直发链路照常工作，仅跳过持久化入队与排空。
2. **异步取消安全**：仅捕获 `Exception`，让 `asyncio.CancelledError` 正常传播，确保优雅停机不被阻塞。
3. **回放期间不误杀**：Worker 接管（adoption）回放历史事件时仅同步更新检测器状态，只在实时事件流中触发熔断。
4. **队列容量上限**：活跃 `pending` 严格封顶 500 行，防止外部渠道长期不可用导致无限积压。

---

## 5. 可观测性与验收标准

### 5.1 可观测性
- Worker 熔断时写入：
  - 运行记录 `metadata.no_progress`（`reason`、`signature`、`count`、`summary`）与 `outcome = "run_failed"`；
  - 任务活动流 `kind="error"` 日志；
  - 返回值携带 `failure="no_progress_loop"`。
- 外发告警失败入队、重试排空、过期与取代均记录结构化日志，并可通过 `outbound_alert_retries` 表直接审计状态分布与积压量。

### 5.2 验收标准
1. 单元测试覆盖 `NoProgressDetector` 的连续重复调用、连续重复报错、文件变更与签名变化 shell 命令重置、只读工具不重置，以及 `WorkerPool` 端到端熔断（验证 `handle.end()`、不触发 Profile fallback、`failure="no_progress_loop"`、`metadata.no_progress`）。
2. PostgreSQL 集成测试覆盖迁移 `2700` 应用/回滚/重应用、`dedupe_key` 去重、500 行上限淘汰、`(15, 60, 240, 600, 1800)` 退避与过期、`recovery` 自动附带 `[补发此前未送达告警摘要]` 并 `superseded` 旧告警、无库优雅降级，以及 `down_alerts.Monitor` 和 `Scheduler` 集成路径。
3. 所有既有 Worker、ratchet（`async_file_io`、`asyncio_wait_for`）、模型调用规范、迁移注册表和 changelog fragment 门禁测试全部通过。
