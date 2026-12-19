# ERD: Employee 模式任务可观测性、Live Worker 唤醒与生命周期修复

## 1. 背景与问题

在 `coordinator_mode == "employee"` 成为默认执行模式后，打开任一 Employee 任务页面会出现多个割裂的体验与可靠性问题：

1. **任务页「对话」与「全部活动」为空（「还没有对话」+「暂无活动」）**：
   - `ManagerAgent._converse` 写 `activity` 时仅读取 `context_envelope.metadata.get("task_id")`，漏掉了 `task:web:<task_id>` / `live_worker_wake` / `delegated_handoff` 路径，导致 `task_id` 恒为 `None`，协调员输出与报错均未落入 `activity` 表。
   - `LiveWorkerPool` 生命周期（派发、完成、失败、释放、`finish_task`）未写入 `activity` 表，也未广播结构化活动事件。
   - `_wake_employee_coordinator` / `wake_coordinator` 通过消息总线以 `source=web` 内部唤醒，但未附带指向 `task-chat:<task_id>` 的 `reply_route`；`ManagerAgent._reply_route` 在 `web` 通道也忽略了显式 `reply_route`；前端 `useWorkTaskConversation` 在 `streamChatThread` 里未处理 `chat.message` 实时事件。
2. **「现在」状态条与 UX 信息缺失**：
   - `WorkNow` 对 `coordinator_mode == "employee"` 且 `phase == "pending"` 的执行中任务回退到原始英文 `任务进行中，阶段 pending`，对已停止任务也无协作摘要。
3. **Live Worker 成功完成不唤醒 Employee 协调员**：
   - `LiveWorkerPool._run_turn_loop` 仅在 `next_state == "failed"` 时唤醒协调员；`outcome == "succeeded"`（进入 `idle`）或 `outcome == "failed"` 但 `error` 为空时均不唤醒协调员，导致任务在所有 Worker 完成后干等。
4. **停止 / 取消 Employee 任务未终止运行中的协调员回合**：
   - `projects.control_task` 在 `employee` 模式下只释放 Live Workers 并改写 DB 状态，未中止 `task:web:<task_id>` 上正在执行的协调员回合，造成任务已显示「已停止」但后台进程仍在执行。
5. **全局总览（`build_overview` / `looper_overview`）漏统计 Employee 任务与 Live Workers**：
   - `build_overview` 仅读取 `TaskRouter.running_planners()` 与旧 `WorkerPool.runs()`，导致 `tasks.in_progress` 与 `running_tasks` / `projects[].tasks.running` 计数不一致。
6. **Employee 协调员在 `agy` 上误调内置 `schedule` 导致回合永久挂起**：
   - `LIVE_WORKERS_CONTRACT` 未明确要求派发 Worker 后立即结束回合、禁止在回合内调用运行时内置定时器/轮询，导致协调员挂住 `session.turn_lock` 且不吐出回合回复。

## 2. 方案设计与权衡

### 2.1 协调员 `task_id` 解析、活动流与对话落盘

- **统一解析**：在 `looper/agents/tiers/manager.py` 提取 `_coordinator_task_id(envelope, session)`，依次读取 `metadata["task_id"]`、`metadata["live_worker_wake"]["task_id"]`、`metadata["delegated_handoff"]["task_id"]`、`session.key` / `target_session_key`（`task:web:<tid>`）、`channel_context["task_id"]`，同时供 `ClaudeRunRecorder` 与 `_converse` 复用。
- **活动流 + SSE 广播**：
  - 在 `ManagerAgent` 新增 `_record_task_activity`，写 `db_activity.insert_activity` 并向 `self._broadcaster.publish(task_id, ..., activity_row=...)` 广播；覆盖协调员回合启动（`phase`）、过程文本/工具里程碑、报错（`error`，`ActivityCategory.STEP_FAILED`）及回合结束摘要（`phase` / `text`）。
  - 在 `LiveWorkerPool` 新增 `_record_task_activity`，覆盖 Worker 派发（`phase`：`dispatched`）、回合成功完成（`phase`：`finished` + `detail` 完整摘要）、回合失败（`error`：`failed` + `detail` 完整错误）、释放（`phase`）、以及 `finish_task` 任务结束（`STEP_FINISHED` / `STEP_FAILED`）。
  - 在 `projects.py` 的 Employee 启动 / 重启 / 停止 / 取消路径写入任务生命周期 `phase` 活动并广播。
- **对话落盘 + 实时流**：
  - `_wake_employee_coordinator`、`wake_coordinator` 为 `envelope.metadata` 写入 `"task_id": task_id` 与 `"reply_route": {"session_id": task_thread(task_id), "message_id": f"emp-{uuid}:reply"}`。
  - `ManagerAgent._reply_route` 在 `origin["channel"] == "web"` 且无 `client_message_id` 时保留显式 `envelope.metadata["reply_route"]`，使 `WebChannelAdapter._add_to_chat` 自动落盘到 `chat_messages`（`task-chat:<task_id>`）并推送 `chat.message` SSE 事件。
  - 前端 `web/src/lib/work-task-conversation.ts` 的 `streamChatThread` 处理 `chat.message` 事件（按 `message_id` 去重追加/更新，并将 `history` 置为 `"ready"`），同时支持未刷新页面的实时呈现。

### 2.2 Live Worker 成功完成唤醒协调员

- `LiveWorkerPool._run_turn_loop`：
  - 修正失败判定：`next_state = "failed" if (result.outcome == "failed" and not result.interrupted) else "idle"`（不再要求 `result.error` 非空）。
  - 成功完成（`next_state == "idle"` 且 `not result.interrupted`、`dispatch_kind == "task"`）时，查询同任务是否仍有 `starting`/`working` 状态的兄弟 Worker：
    - 若已全部结束（0 个在跑）：**立即**通过合并队列唤醒协调员（`reason="worker_completed"`）；
    - 若仍有兄弟 Worker 在跑：按短防抖（默认 `2.0s`）合并唤醒，避免多 Worker 同时结束触发风暴，同时保证协调员永远不会被遗漏。

### 2.3 停止 / 取消 Employee 任务时中止协调员回合

- 在 `ManagerAgent` 新增 `stop_coordinator_session(session_key, *, via="task_stop")`：查找该 `session_key` 上正在运行的活跃回合，能中断则调用 `stop_turn`，若被卡住或不可中断则取消 `token.cancel` 并调用该会话的 `_claude.stop(kill=True)`，确保后台进程真正终止。
- 在 `projects.control_task`（`action in ("stop", "cancel", "start_over")`）的 Employee 分支中通过 `live_workers` 注入的回调（由 `serve.py` 绑定到 `managers`）调用 `stop_coordinator_session(coord_key)`，同时清理该任务的待触发唤醒定时器。

### 2.4 Overview 统计与 `agy` 回合约束

- `build_overview` 接收可选 `live_workers` 参数，查询活跃 `employee` 任务并纳入 `planners`（保持 `_PLANNER` schema 兼容，使用 `agent_id=f"employee-{task_id}"`），同时将运行中的 Live Workers 计入 `projects[].workers` / `projects[].reviewers` 与 `agents.workers` / `agents.reviewers`，保证 `tasks.in_progress`、`running_tasks` 和 `projects[].tasks.running` 口径一致。
- 在 `LIVE_WORKERS_CONTRACT` 与 `_wake_employee_coordinator` 中明确要求：派发 Worker 后立即结束当前回合等待 Looper 自动唤醒，禁止在回合内调用运行时内置 `schedule` / timer / sleep 做长周期轮询。

### 2.5 前端 UX 改进（`WorkNow` 与 `work.tsx`）

- `WorkNow`（`web/src/components/work-now.tsx`）新增对 `coordinator_mode === "employee"` 与可选 `liveWorkers` 状态的感知：
  - 不再向用户暴露原始英文 `阶段 pending`；
  - 在「现在」条中清晰展示中文状态与 Worker 聚合计数（如 `数字员工协作中 · 1 运行中 · 2 失败` / `任务已停止 · 1 已完成 · 2 失败`）；
  - 结合 `chat.message` 实时写入 `task-chat:<task_id>`，`WorkNow` 展开区与「对话」主区域可直接显示协调员最新播报与结论；
  - 活动流中失败 Worker 自动以红色展开卡片呈现错误原因。

## 3. 边界、兼容与故障兜底

- **Schema 兼容**：不改动 `activity` / `chat_messages` 表结构；不破坏 `/api/v1/system/overview` 的 closed JSON Schema（`_OVERVIEW`）。
- **无重复消息**：`chat.message` 按 `message_id` 去重；协调员结束时的活动记录使用 `kind="phase"` 摘要，正文进入 `task-chat:<task_id>` 对话流，避免在「对话」主区域出现双份正文。
- **广播失败兜底**：所有 `insert_activity` / `broadcaster.publish` / `stop_coordinator_session` 调用均做异常隔离，不阻塞核心执行或停止流程。
- **零新增全局请求**：前端不新增任何启动期或壳层 `/api/v1/*` 请求，确保 `tests/test_gate_pagination_browser.py` 与既有浏览器测试不受影响。

## 4. 验收与验证计划

1. **后端单测（pytest）**：
   - Employee 协调员活动写入（含 `task:web:` 回退）与 `broadcaster` 广播测试；
   - `reply_route` 透传到 `WebChannelAdapter._add_to_chat` 落盘 `task-chat:<task_id>` 测试；
   - Live Worker 成功完成（最后一位立即唤醒 + 并发防抖）与无 error 文本失败唤醒测试；
   - Live Worker 生命周期活动写入与 `finish_task` 活动写入测试；
   - `control_task(stop/cancel)` 中止正在执行的 Employee 协调员回合测试；
   - `build_overview` 统计活跃 Employee 任务与 Live Workers 测试。
2. **前端单测（vitest）**：
   - `work-task-conversation.test.tsx` 新增 `chat.message` 实时 SSE 追加、去重与从空状态切换为 ready 测试；
   - `work-now.test.tsx` 新增 Employee 模式状态文案（无 `阶段 pending`）与 Worker 计数摘要测试。
3. **独立 UX Evaluator 审核 + 实测验证**：
   - 重新构建 `web/dist`，在独立隔离端口或实机验证前端渲染、中英/明暗一致与交互体验，提交 PR、等待 CI 全绿并无未解决评论后合入并重启本机服务。
