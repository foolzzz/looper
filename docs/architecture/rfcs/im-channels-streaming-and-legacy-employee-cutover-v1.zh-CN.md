# ERD：即时通讯渠道流式体验、实时插话与历史任务数字员工切换（v1）

- **状态**：实施中（Tier L2）
- **目标版本**：`v2.15.92`
- **关联文档**：
  - [agent-system.md](../agent-system.md)
  - [lark-single-card-and-graceful-interrupt.zh-CN.md](lark-single-card-and-graceful-interrupt.zh-CN.md)
  - [live-employee-coordinator-and-workers-v0.zh-CN.md](live-employee-coordinator-and-workers-v0.zh-CN.md)
  - [wave19-secretary-latency-and-playbook-cli-v0.zh-CN.md](wave19-secretary-latency-and-playbook-cli-v0.zh-CN.md)

## 1. 背景与目标

Looper 在 Web 面板上已完成 4-Cut 首字低延迟优化、`thinking_delta` / `tool_start` 实时事件流与全角色 `delivery=steer` 实时插话，并将新建任务默认切换至数字员工（`coordinator_mode="employee"`）协调模型。然而在 Lark 与 Telegram 即时通讯渠道以及存量历史任务上仍存在五类体验缺口：

1. **存量历史 `planner` 任务重跑仍回退旧管线**：此前 `start_ready_task()` 已在默认模式为 `employee` 时将 `ready`/`draft` 任务切到数字员工，但对已经失败、停止或取消的历史 `planner` 任务执行 `restart` / `start_over` 时，仍走旧的 `TaskRouter` 路径。
2. **Manager Cut 1（T+0ms 即时确认）仅对 Web 开放**：Lark（`lark` / `lark_bot`）与 Telegram 普通对话消息仍需等待完整 `_prepare_turn` 查库与装配后才发出首个 `thinking` 状态事件，感知启动延迟高。
3. **IM 渠道 `delivery=steer` 实时插话受阻且存在孤儿 `⏳` 状态气泡缺陷**：
   - 在默认配置（`MidTurnMode.OFF`）下，Lark / Telegram 显式携带 `delivery="steer"` 的操作员追问无法实时注入支持 `MidTurnInput` 的运行中回合。
   - 当非 Web 追问成功并入当前回复时，`mid_turn_input` 发送了 `phase=True` 的「已并入当前回复」状态更新，但同会话合并后不会为该追问 `envelope.id` 发送独立的 `AGENT_REPLY`，导致 Lark / Telegram 为该追问新建一条永远不会关闭的 `⏳ 处理中：已并入当前回复 · 0s` 孤儿状态消息。
4. **`status_line.py` 尚不识别 `thinking_delta` / `tool_start` 且编辑预算写死**：`StatusKind` 未区分思考增量与工具启动事件，也不识别 `merged_ack`；`StatusLines` 将 Lark 普通消息 20 次编辑上限（`18` 次进度 + 1 次终态）写死为全局默认值，限制了无编辑次数上限的 Telegram 渠道。
5. **耐用通道收件箱 SQLite 写入开销偏高**：`SQLiteInbox` 派生类（`LarkInbox` / `TelegramInbox`）在默认 rollback journal + `synchronous=FULL` 模式下，每条入站回执与游标落盘都触发完整同步刷盘，增加高并发消息下的写延迟。

本方案按三个解耦波次推进：
- **基础与共享层（本变更）**：历史任务重跑自动切换 `employee`、Cut 1 开放至 Lark/Telegram、IM 实时 `steer` 与孤儿气泡修复、`status_line` 分类与每渠道编辑预算、`SQLiteInbox` WAL+NORMAL。
- **Lark 流式卡片层（后续独立波次）**：基于 `StatusKind.THINKING` / `TOOL_START` 渲染飞书流式卡片与增量文本更新，并在运行中追问自动附加 `delivery="steer"`。
- **Telegram 流式渲染层（后续独立波次）**：利用 `max_edits=None` 与更短 `min_edit_interval` 实现 Telegram 实时草稿/流式编辑体验，并在运行中追问自动附加 `delivery="steer"`。

## 2. 方案设计

### 2.1 历史 `planner` 任务重跑自动切换至 `employee`（`looper/agents/projects.py`）

在 `control_task()` 中复用与 `start_ready_task()` 一致的判定条件：
- **触发条件**：`action in ("restart", "start_over")`、`task.get("coordinator_mode") != "employee"`、`not task.get("workflow")`、`lw is not None`（已装配 `LiveWorkerPool`）且 `await default_coordinator_mode() == "employee"`。
- **状态持久化**：使用标准协调会话键 `coord_key = str(task.get("coordinator_session_key") or task_key(task_id).text)`，调用 `db_live_workers.set_task_coordinator(task_id, coordinator_mode="employee", coordinator_session_key=coord_key)` 持久化切换，并同步更新内存中的 `task` 字典。
- **故障保持清理**：当 `operator_actor is not None` 且 `failure_handling` 处于 `act` 模式时，在 `employee` 的 `restart` / `start_over` 分支同样调用 `service.operator_reset(...)` 清理遗留的故障保持状态。
- **唤醒与隔离边界**：
  - 进入既有 `employee` 的 `restart` / `start_over` 分支：`start_over` 销毁旧 worker 句柄，`restart` 释放旧句柄，状态置为 `executing`，唤醒数字员工协调器。
  - `stop` / `cancel` 严格保持任务当前模式，不触发切换，确保仍在运行的历史 `planner` 任务仍通过 `TaskRouter` 停止或取消。
  - 显式绑定 `workflow` 的任务，或 `default_coordinator_mode() != "employee"`（如显式设置 `LOOPER_DEFAULT_COORDINATOR_MODE="planner"` 的兼容环境）保持原路径不变。

### 2.2 Manager Cut 1 开放至 Lark 与 Telegram（`looper/agents/tiers/manager.py`）

- 将 `_is_instant_ack_eligible(text, envelope)` 允许的来源渠道从仅 `"web"` 扩展为 `{"web", "lark", "lark_bot", "telegram"}`。
- 保持命令（`/new`、`/help`、`/stop`、`/status`、`/todo`、`/gates`、`/gate`、`/profile`）、引用回复（`quote_ref`）、快捷路由（gate / intent / ledger / memory / cost_hold）及 API client 全部排除。
- `_emit_instant_ack()` 仅对 Web 非 API client 发送 `turn_started`，对全部符合条件的渠道在进入查库/准备步骤前立即发出一次 `STATUS_UPDATE(text="thinking", phase=True, activity="thinking")`，并置 `early_status_thinking_sent = True` 防止重复发送。
- 严格保持 `ManagerAgent._prepare_turn` 中每个 `await` 均由 `token.step(...)` 或 `token.keep(...)` 包裹的不变量。

### 2.3 IM 渠道实时 `delivery=steer` 与消除孤儿 `⏳` 气泡（`looper/agents/mid_turn_input.py`、`manager.py`）

1. **开放 Lark / Telegram 的显式 `delivery="steer"` 实时注入**：
   - `mode()` / `enabled()` / `can_steer()` 语义保持不变，确保 `MidTurnMode` 开关契约与既有配置测试不受影响。
   - `MidTurnInputs.open()` 对所有满足 `TurnOrigin.USER`、`Capability.MID_TURN_INPUT` 与 `isinstance(claude, MidTurnInput)` 的回合建立运行中跟踪槽位（无合并输入时 `close`/`reply`/`finish` 均为零开销空操作）。
   - `MidTurnInputs.merge()` 与 `_merge()` 在 `delivery == "steer"` 且来源为 Lark（`lark` / `lark_bot`）或 Telegram 时，即使全局 `MidTurnMode` 为 `OFF`，也允许进入合并判定；所有既有安全与边界校验（操作员身份校验 `_operator()`、未开启会话路由时的同会话校验、命令/引用/门禁/意图/附件排除、未决确认阻塞、`MAX_MERGED` 上限）继续严格执行。
   - Web 渠道的 `delivery="steer"` 仍遵循 `MidTurnMode` 开关；非 `steer` 或 `delivery="queue"` 维持原有行为。
   - 在 `ManagerAgent._message_loop()` 中，当 `self._router.target(envelope)` 返回 `None` 且收到 Lark/Telegram `USER_MESSAGE` 时，改派给 `MAIN_SESSION` 的串行 worker，避免 `_message_loop` 内联阻塞导致后续 `delivery="steer"` 追问无法被及时读取与合并。
2. **消除合并追问的孤儿 `⏳` 状态气泡**：
   - `ManagerAgent._send_status()` 新增可选关键字参数 `merged_ack: bool = False`，为真时在 payload 中写入 `"merged_ack": True`。
   - `MidTurnInputs._merge()` 在确认写入并持久化追问后，改为调用 `_send_status(envelope, "已并入当前回复", phase=False, merged_ack=True, ...)`。
   - Web SSE 适配器（`web.py`）仍将其映射为 `agent.phase`（保留 `label` 与 `steer="merged"`）；Lark 与 Telegram 通过 `status_kind()` 将 `merged_ack=True` 归类为 `StatusKind.IGNORED`，绝不为被合并追问打开无 `AGENT_REPLY` 关闭的孤儿进度气泡。

### 2.4 `status_line.py` 事件分类与每渠道编辑预算（`looper/agents/channels/status_line.py`）

- `StatusKind` 新增 `THINKING = "thinking"` 与 `TOOL_START = "tool_start"`。
- `status_kind(payload)` 判定顺序：
  1. `payload.get("merged_ack") is True` → `StatusKind.IGNORED`
  2. `payload.get("delta")` → `StatusKind.IGNORED`
  3. `payload.get("kind") == "thinking_delta"` 或非空字符串 `payload.get("thinking_delta")` → `StatusKind.THINKING`
  4. `payload.get("kind") == "tool_start"` 或映射类型 `payload.get("tool_start")` → `StatusKind.TOOL_START`
  5. `payload.get("phase")` → `StatusKind.PHASE`
  6. 非空 `text` → `StatusKind.PROGRESS`，否则 `StatusKind.IGNORED`。
- `phase_label(payload)` 在回退单行模式下为 `TOOL_START` 渲染简洁单行状态（如 `🔧 读文件 (Read)` / `🔧 <tool_name>`），为 `THINKING` 渲染折叠空白且截断尾部的单行摘要（`思考中：…`）。
- `StatusLines.__init__` 新增：
  - `min_edit_interval: float | None = None`（为 `None` 时沿用 `interval` / `EDIT_INTERVAL_SECONDS`）。
  - `max_edits: int | None = _UNSET`（缺省保留 `MAX_PROGRESS_EDITS = 18` 以适配飞书普通消息 20 次编辑上限；显式传入 `max_edits=None` 解除编辑次数上限并在超过热身期后维持固定 `min_edit_interval`，供 Telegram 使用）。

### 2.5 耐用通道收件箱切换至 WAL + NORMAL（`looper/agents/channels/sqlite_inbox.py`）

- 在 `SQLiteInbox.open()` 的单线程执行器初始化路径 `_open_and_configure()` 中，子类 `_open(path)` 完成建表与提交后统一执行：
  - `PRAGMA journal_mode = WAL`
  - `PRAGMA synchronous = NORMAL`
  - `PRAGMA busy_timeout = 5000`
- 统一在基类配置，同时覆盖 `LarkInbox` 与 `TelegramInbox`，且全程在收件箱独占 I/O 线程上执行，不阻塞主事件循环、不引入异步函数内同步 I/O。

## 3. 边界、异常兜底与监控验收

- **安全与故障隔离**：
  - 非操作员发送的 IM `delivery="steer"` 仍被 `_operator()` 拦截并回退为独立排队回合；命令与引用回复永不错误合并。
  - 若 `write_mid_turn` 返回 `False` 或底层不支持 `MidTurnInput`，追问安全回退至 `dispatch()` 并发送 `steer="queued"` 状态（该追问将拥有独立的 `AGENT_REPLY` 关闭其状态行）。
  - `SQLiteInbox` WAL 模式下在进程崩溃重启时由 SQLite WAL 自动恢复已提交事务，`busy_timeout=5000` 避免短时并发读写直接抛 `OperationalError: database is locked`。
- **可观测与验收**：
  - 通过既有 `turn_metrics` 记录首字确认（`ack_ms`）与合并输入指标（`metadata.merged`），验证 IM Cut 1 与实时 `steer` 生效。
  - 单元测试与数据库测试覆盖：历史 `planner` 任务 `restart`/`start_over` 自动切 `employee` 及负例（`stop`/`cancel`/带 `workflow`/`default_coordinator_mode="planner"`）；Cut 1 渠道准入与 `test_manager_stop_faults.py` AST 门禁；IM `delivery="steer"` 注入与非 Web `merged_ack=True` 无孤儿气泡；`StatusKind` 与 `StatusLines(max_edits=None, min_edit_interval=...)`；`SQLiteInbox` WAL/NORMAL/busy_timeout 与耐用性/事件循环不阻塞测试；`asyncio.wait_for` 与同步文件 I/O 棘轮测试。
