# RFC：Lark 单卡原地更新、私聊直批关卡与运行时优雅中断 RPC

- **状态：** 设计中 → 实现中
- **相关模块：** `looper/agents/channels/lark_single_card.py`、`looper/agents/channels/lark.py`、`looper/agents/runtimes/codex.py`、`looper/agents/runtimes/codex_steer.py`、`looper/agents/runtimes/runner/session.py`

## 1. 背景与目标

本改动围绕两条独立的后端体验与稳定性能力展开，严格收敛改动范围，不修改数据库 schema、前端界面或消息路由主契约：

1. **Lark 交互与卡片体验优化（Part A）**：
   - **单卡原地节流更新**：在流式进度/状态更新场景下，使用单张交互卡片（interactive card）原地 `PATCH` 更新，按最小间隔（默认 `1.5s`）节流并合并中间状态，最终完成答复始终立即刷出；当卡片创建/原地更新失败或无 `message_id` 时，安全降级到普通回复发送，确保最终消息不丢失。
   - **超 4,000 字符报告折叠**：当 Lark 卡片 Markdown 文本超过 `4000` 字符时，截取预览并自动闭合被截断的围栏代码块（`` ``` `` / `~~~`），附带简洁折叠摘要页脚，确保总长度严格不超过上限且 Markdown 结构合法，避免 Lark API 拒收超长卡片。
   - **操作员私聊直批关卡**：操作员在私聊（`p2p` DM，仅限私聊、严禁群聊）发送明确审批/驳回短语（`通过` / `批准` / `继续` / `同意` / `approve`；`驳回` / `拒绝` / `取消` / `reject`）时，查询当前等待中的 `UserGate`：仅当存在**唯一 1 条**活跃等待关卡时直接落库并唤醒 Planner，同时回复简洁确认；当存在 `0` 条或 `>= 2` 条时不做猜测，原样透传给 Manager 正常对话处理。

2. **运行时优雅中断 RPC（Part B）**：
   - 在中断/取消并强制终止运行中的 turn/进程之前，优先发送带 `1.5s` 上限（`async with asyncio.timeout(1.5):`）的优雅中断控制命令：
     - **Codex (`codex.py` / `codex_steer.py`)**：若存在活跃的 app-server turn 与可写传输，发送 JSON-RPC `turn/interrupt` 请求。
     - **Pi / DSH Runner (`runner/session.py`)**：向活跃 runner 会话发送优雅 `abort` / `session/cancel` 控制命令，等待上限 `1.5s`。
   - 严禁使用 `asyncio.wait_for(...)`；优雅中断超时、失败或传输已关闭时静默记录日志并平滑回退到现有 kill / invalidate / close 清理路径，不向外抛出未捕获异常。

## 2. 方案设计

### 2.1 Lark 单卡原地节流与超长折叠（`lark_single_card.py`）

- **类型与常量**：
  - `DEFAULT_THROTTLE_INTERVAL_SEC = 1.5`
  - `MAX_CARD_MARKDOWN_CHARS = 4000`
  - `SingleCardOutcome`（dataclass：`success`, `message_id`, `used_fallback`, `error`）
  - `GateDecision(StrEnum)`（`APPROVE = "approve"`, `REJECT = "reject"`）
- **折叠函数 `fold_card_markdown(text, *, max_chars=4000)`**：
  - `len(text) <= max_chars` 直接原样返回。
  - 超过上限时预留摘要页脚与最多一个围栏闭合行预算，优先在换行边界截断；逐行扫描截断前缀中的围栏代码块状态（支持 `` ``` `` 与 `~~~` 及多反引号围栏）：
    - 若截断位置落在未闭合的代码块内，自动补齐对应围栏闭合行；
    - 若截断末尾恰好是一个尚无正文的空起始围栏行，回退移除该孤立起始行；
  - 拼接摘要页脚（含总字数与省略字数提示），保证最终输出长度 `<= max_chars`。
- **卡片构建 `build_reply_card(text, *, max_chars=4000, mention=None, buttons=())`**：
  - 经 `fold_card_markdown` 折叠后委托 `card_actions.lark_card(card_actions.Card(...))` 生成卡片 JSON 2.0，自动复用图片中和（`neutralize_images`）以遵守出站安全契约。
- **单卡会话 `SingleCardReply` 与管理器 `SingleCardTracker`**：
  - `push_progress(text)`：记录最新 `pending_text`（自动合并中间更新）；首次调用发送初始卡片并记录 `message_id` 与时间戳；后续在距上次写入 `< min_interval` 时仅安排至多一个 trailing task，等待剩余间隔后刷出最新合并内容；若已超过间隔则立即原地 `update_card`。
  - `finish(final_text)`：标记 `finalized` 并取消/等待未执行的 trailing task，避免旧进度覆盖终态；若存在健康 `message_id`，**无视节流间隔立即刷出**折叠后的终态卡片；若 `update_card` 失败或从未拿到 `message_id`，调用 `send_fallback(final_text)` 发送常规回复并标记 `used_fallback=True`。
  - `SingleCardTracker`：按 `correlation_id` 维护有界活跃单卡表（上限 200），提供 `update_progress`、`finalize`、`dismiss`、`stop`。
- **接入 `LarkChannelAdapter`**：
  - 支持通过构造参数 `single_card_streaming=True` 或信封 `metadata["single_card"] = True`（且传输支持卡片写入）启用单卡原地流式更新，不影响默认 `StatusLines` 路径的既有行为。
  - `stop()` 时统一清理 `self._single_cards.stop()`。

### 2.2 操作员私聊直批关卡

- **短语识别 `parse_dm_gate_decision(text) -> GateDecision | None`**：
  - 去除首尾空白与末尾常见句末标点（`.`, `。`, `!`, `！`），ASCII 转为小写后做**精确集合匹配**（不做子串匹配，防止误触发）：
    - `APPROVE`：`{"通过", "批准", "继续", "同意", "approve"}`
    - `REJECT`：`{"驳回", "拒绝", "取消", "reject"}`
- **入口约束与执行链路（`LarkChannelAdapter._prepare_scoped_event`）**：
  - 仅在 `not group`（`chat_type == "p2p"`）、`not bot`、文本类型消息且 `parse_dm_gate_decision(text)` 命中时触发。
  - 校验 `is_operator_sender(sender_open_id, operator_id)`（非操作员不触发）。
  - 查询当前活跃等待关卡（`limit=2`，默认走 `db.user_gates.open_gates(2)`，支持测试注入 loader）：
    - `len(gates) != 1`：不猜测，直接 fall through 到 Manager 正常对话。
    - `len(gates) == 1`：调用 `gate_service.post_message(..., end=True, from_operator=True, via=f"dm_direct:{channel_type}")` 写入操作员审批/驳回决定并唤醒 Planner，随后在私聊发送简洁确认消息并返回已处理，不再投递给 Manager。
  - 查询或落库出现异常时记录 warning 并回退到正常 Manager 流程，不吞消息。

### 2.3 运行时优雅中断 RPC（`1.5s` `asyncio.timeout`）

- **Codex (`looper/agents/runtimes/codex.py` + `codex_steer.py`)**：
  - 定义 `GRACEFUL_INTERRUPT_TIMEOUT_SEC = 1.5`。
  - 提供 `send_turn_interrupt(...)` 辅助函数与 `CodexChannel.interrupt(*, timeout=GRACEFUL_INTERRUPT_TIMEOUT_SEC) -> bool`：
    - 仅在存在活跃 `thread_id`、`turn_id` 且传输未关闭时发送 JSON-RPC `turn/interrupt` 请求；
    - 全程由 `async with asyncio.timeout(timeout):` 保护；
    - 超时、传输关闭、管道错误或 RPC 错误时清理挂起状态并返回 `False`，不抛未捕获异常。
  - `ResidentCodex.interrupt()` 与 `ResidentCodex.stop()` 在调用基类进程树清理之前先执行 `_graceful_interrupt()`；`ProcessRun.end()` 在结束 Codex app-server 进程前先调用 `channel.interrupt()`。
- **Pi / DSH Runner (`looper/agents/runtimes/runner/session.py`)**：
  - 定义 `GRACEFUL_ABORT_TIMEOUT = 1.5`。
  - 新增 `RunnerSession._graceful_abort(lease, turn, *, timeout=GRACEFUL_ABORT_TIMEOUT) -> bool`：
    - 使用 `async with asyncio.timeout(timeout):` 向活跃会话发送优雅 `abort` 控制 RPC（若 bridge 暴露 `abort` 则调用 `abort`，否则调用标准 runner 协议的 `cancel_turn` / `session/cancel`，在 Pi/DSH runner 侧触发 `agent.abort()`）；
    - 若返回 `ErrorCode.NOT_RUNNING` 视为已停止；若超时、连接已断开或 RPC 失败则记录日志并返回 `False`，交由现有 `supervisor.invalidate` / `_close_lease` 清理路径兜底，不抛出未处理异常。
  - `_cancel_turn()` 先执行 `_graceful_abort`，失败或超时立即走 invalidate 回退；成功后再等待 `wait_settled`。`stop()` 在存在活跃 turn 但未走 `interrupt()` 时同样先尝试 `_graceful_abort` 再关闭租约。

## 3. 边界与异常处理

- 不在任何 `async def` 中执行同步文件 I/O（保持通过 `tests/test_async_file_io_ratchet.py`）。
- 不引入任何硬编码模型或 provider 名称（遵守 RFC 0001）。
- 全程使用 `asyncio.timeout(...)`，不新增任何 `asyncio.wait_for(...)`。
- 所有卡片 Markdown 均经 `card_actions.lark_card`（内含 `neutralize_images`），满足出站安全契约。

## 4. 验收与测试计划

- `tests/test_lark_single_card.py`：
  - 节流（`1.5s` 最小间隔）、中间更新合并、终态强制刷新、patch 失败及无 `message_id` 时回退常规回复；
  - 超 `4000` 字符折叠（普通长文、未闭合代码围栏、嵌套/多反引号围栏、`~~~` 围栏、总长严格 `<= 4000`）；
  - 操作员私聊直批：1 个等待关卡（批准/驳回）、0 个关卡、2+ 个关卡（不猜测透传）、群聊消息忽略、非操作员忽略。
- `tests/test_graceful_interrupt_rpc.py`：
  - Codex `turn/interrupt` RPC 成功路径、`1.5s` 超时回退 kill/close 路径、传输已关闭安全返回；
  - RunnerSession `abort` / `cancel_turn` RPC 成功路径、`1.5s` 超时回退 invalidate/close 路径、连接断开安全返回。
- 回归验证：运行上述新测试及全部 `tests/test_*lark*.py`、`tests/test_*codex*.py`、`tests/test_*runner*.py`、`tests/test_async_file_io_ratchet.py`。
