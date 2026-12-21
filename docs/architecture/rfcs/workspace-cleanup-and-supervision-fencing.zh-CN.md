# ERD：工作区自动清理、跨任务检索、Live Worker 计价与失联隔离（`v2.15.96`）

- **状态**：已定稿，进入实施
- **目标版本**：`v2.15.96`

## 1. 背景与目标

本轮针对 Looper 线上运行态观测与架构对比中发现的 6 类高优工程短板做集中治理，目标是在不破坏既有安全边界与契约测试的前提下，一次交付以下能力：

1. **消除 `agent_profiles.list` 同步 CLI 登录探测阻塞**：`agent_profiles.list` 仅返回 Profile/Runtime/Model，却触发了 5 个 OAuth runtime 的串行子进程探活（实测可达 ~6 秒）。改为按需跳过登录探测，并对需要登录态的路径启用并发 `asyncio.gather` 与短时 TTL 缓存。
2. **补齐 Live Worker 花费计算与订阅等价归因**：`LiveWorkerPool` 当前在回合结束时丢弃了 `Launch` 对象，未调用 `launch.price(...)`，且将 `0.0` 折叠为 `None`，导致 Codex/Grok/ACP 等 Live Worker 的 `llm_records.cost_usd` 为 `NULL`、全局花费状态退化为 `unknown`。补齐 `Launch` 持有、按 `launch.price` 计价、保留 `0.0` 已知花费及 `subscription_equivalent` 元数据标记。
3. **打通 API Client `loopercli task-create --start` 并增强策略拒绝可观测性**：服务端 `client_policy` 保持既有最小权限契约不变，新增 `refusal_with_reason` 为服务端日志补齐结构化 `policy_reason`；`loopercli` 在非 operator 客户端遇到 `task-create --start` 403 且仅含允许字段时，自动降级为 `task_create`（不含 `start`）+ `task_control.start` 两步调用。
4. **Live Worker 失联隔离（Dispatch Fencing：`looper_worker_stop(action="abandon")`）**：当某 Worker 进程挂死或长时间无响应时，允许协调器立即对其 `dispatch_id` 进行隔离（fence），秒级释放席位供替代 Worker 启动，同时异步回收旧进程并拦截迟到的 `looper_worker_done` 与回合写回，避免状态污染。
5. **工作区与陈旧任务自动清理（`workspaces.cleanup_preview` / `workspaces.cleanup_run`）**：提供 operator 只读预览与安全执行接口，自动识别并安全提交清理超期非运行态任务的 worktree、校验并回收孤儿 worktree 目录、归档超期失败/停止任务，并将指向已归档/不存在 Manager 的任务重新归属到默认 `manager`。
6. **跨任务/协作室/Live Worker 统一检索与 PR 引用反查（`tasks.search`）**：提供只读全局检索接口（自动生成 `loopercli tasks search`），支持按 PR 链接/简写、任务分支、任务正文、Live Worker 摘要及协作室消息统一检索。

## 2. 接口与契约设计

### 2.1 Profile 注册表探活优化
- `profile_registry._registry_view(*, server_claude="claude", manager_id=None, include_logins=True)`：当 `include_logins=False` 时跳过 `_logins()`；公开 `registry_view` 保持签名不变。
- `_logins(providers)` 使用 `asyncio.gather` 并发调用各 OAuth runtime 自带缓存的 `login_view()`，不再叠加第二层静态 TTL 缓存，确保 `clear_login_problem()` 与测试环境即时反映最新库内状态。
- `ops/config.py::_profiles` 在 `action == "list"` 时传 `include_logins=False`。

### 2.2 Live Worker 计价与归因
- `_open_live_session` 将 `Launch` 挂在 `session._looper_launch` 并持久化到 `_LiveHandle.launch`。
- `_build_record_metadata` 合并 `launch.record()` 中的 `llm_model` 与 `pricing`，并在 `provider.auth == "oauth"` 时写入 `accounting_basis = "subscription_equivalent"`。
- 回合结束时：若 `launch.price is not None`，通过 `launch.price(actual_model, Usage(...))` 计算花费，保留 `0.0`（不再折叠为 `None`），并向 `db_llm_records.finish_record` 透传 `cost_source=launch.cost_source.value` 与 `model=actual_model`。托管型 `coco`/`acp` 账号仍遵循 `pricer` 规则保持 `None`（不借用 `BUILTIN_PRICES`）。

### 2.3 `client_policy` 诊断与 `loopercli task-create --start` 兼容
- `client_policy.refusal_with_reason(...) -> tuple[str, str] | None` 返回 `(message, reason_code)`；`refusal(...)` 保持原有返回文案完全不变。
- `http_server.py` 在 `client_policy` 拒绝请求时于服务端日志附带 `policy_reason=...`。
- `loopercli._run_generated` 保持首次请求原样发出；若非 operator 调 `task_create` 携带 `start=True` 收到 `403 forbidden` 且其余字段属于 `{"requirement", "title", "project"}`，自动走 `task_create`（去 `start`）→ `task_control.start` 并合并返回结果。

### 2.4 Live Worker 失联隔离（`abandon`）
- `looper_worker_stop` 的 `action` 枚举扩展为 `["interrupt", "release", "kill", "abandon"]`，新增可选字段 `reason`（最大 500 字符）。
- `LiveWorkerPool` 维护有界 `_fenced_dispatches: OrderedDict[str, str]`（上限 2048）与 `_LiveHandle.fenced`：
  - `abandon` 立即登记 fence、从 `_handles` / `_by_seat` 摘除席位、写库 `state='failed', last_outcome='failed', last_summary='[abandoned] ...'`，并在后台带 5s 超时异步停止旧进程。
  - `record_worker_done` 命中 fenced dispatch 返回 `CONFLICT`；`_run_turn_loop` 结束时命中 fence 仅将自身 `llm_record` 标记为 `interrupted` 后立即退出，不改写 `live_worker_dispatches` 或发送房间消息。

### 2.5 工作区清理接口（Operator-Only）
- `POST /api/v1/workspaces/cleanup_preview`（`risk="read"`, `operator_only=True`, `level=ActionLevel.INSIDE`）
- `POST /api/v1/workspaces/cleanup_run`（`risk="write"`, `operator_only=True`, `level=ActionLevel.MACHINE`）
- 入参（Closed Schema）：`older_than_days`（默认 7，0–3650）、`statuses`（默认 `["completed", "cancelled", "failed", "stopped"]`）、`archive_stale_tasks`（默认 `true`）、`reattribute_orphaned_managers`（默认 `true`）。
- 安全边界：绝不触碰 `running`/`waiting`/`init`/`ready` 任务；清理 worktree 前一律调用既有 `task_workspaces.finish` / 孤儿校验逻辑先提交未提交改动到任务分支，无法安全校验的目录跳过并记录在 `skipped` 数组中，绝不丢数据。

### 2.6 统一跨任务检索与引用反查（Operator-Only）
- `POST /api/v1/tasks/search`（`risk="read"`, `operator_only=True`, `level=ActionLevel.INSIDE`）
- 入参（Closed Schema）：`query`（必填 1–500 字符）、`project_id`（可选）、`include_archived`（默认 `true`）、`limit`（1–50，默认 20）。
- 覆盖来源：`reference`（`entity_watches` 的 `entity_ref`/`pr_url` 含 GitHub PR URL 归一化，以及 `task_worktrees.branch`）、`task`（`tasks`）、`live_worker`（`live_worker_dispatches`）、`room_message`（`room_messages`）；所有 `ILIKE` 查询严格转义 `%`、`_`、`\`。

### 2.7 `agy` 空闲运行目录回收短路与异步卸载
- `looper/agents/runtimes/agy.py::_remove_idle_homes` 新增 `_home_is_idle(home, cutoff)`：先以 O(1) `lstat` 判定顶层目录 `st_mtime >= cutoff` 即直接短路返回，跳过 `< 24h` 活跃/近期目录的整树 `rglob("*")`；仅对超期顶层目录用 `os.scandir` 遍历并在首个新鲜子节点处立即短路，语义与既有 `RUN_HOME_IDLE_SEC` 完全等价。
- `looper/agents/processor.py` 将 `system_prompt.write_file` 与 `launch.runtime.run_command` 经 `asyncio.to_thread` 卸载出主事件循环，避免集中清理过期目录时阻塞 `asyncio` 调度。

### 2.8 任务级可展开智能体树与会话直达（`web/`）
- 新增共享懒加载组件 `web/src/components/work-task-agents.tsx`（`TaskAgentsToggleButton`、`TaskAgentsTree`、`workTaskAgentHref`）：
  - 默认折叠零启动请求（不触发任何额外 `/api/v1/*` 启动流量，保持 `test_gate_pagination_browser.py` 全绿）。
  - 展开单个任务时按需并发读取 `/api/v1/live_workers/list`、`/api/v1/tasks/detail` 与共享去重的 `/api/v1/operator_chat/targets`，展示主会话（数字员工协调器名或规划者）、Live Worker / 异步跟审席位及历史步骤 Worker/Reviewer，点击任意智能体即直达该智能体会话。
  - 统一接入 `WorkList`（`ProjectTaskTree`、`AttentionGroups`、`最近完成`）、`TasksPage`（`#tasks`）与 `TaskDetailPage`（`EmployeeExecutionSummary` 的「查看会话」入口），并在 `WorkPage` 支持 `#work/task/<taskId>/agent/live-<dispatchId>` 深链与同任务切回主会话。

## 3. 边界、异常兜底与验收标准
- 新增 3 个 `/api/v1` Operation 均写入 `tests/operation_levels.json`，确保 `test_tool_levels.py` 与 `test_client_policy.py` 全绿。
- 所有新增功能在 `tests/test_orca_parity_and_runtime_fixes.py` 中覆盖单测与真实 PostgreSQL 集成测试，并连同既有定价/策略/CLI/工具分级回归集全量通过。
- 上线后在本地服务实测：`agent-profiles list` 耗时 `< 300ms`、`task-create --start` 403 风暴消除、`workspaces cleanup-preview` 与 `tasks search` 真实回读正常。
