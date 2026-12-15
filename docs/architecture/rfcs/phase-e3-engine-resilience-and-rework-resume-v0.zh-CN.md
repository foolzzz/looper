# RFC：Phase E3 单机引擎韧性、Worker 返工会话续跑、清醒时钟与 Keeper 加固 v0

- **状态：** 实现中（Phase E3）。
- **范围：** 单机常驻控制面与 Worker 执行链路上的四项韧性增强：
  1. **清醒时钟（Awake-Only Clock）**：在 macOS 休眠/合盖期间冻结运行与等待超时计时，消除笔记本休眠唤醒后的误杀；
  2. **Worker 返工温启动续跑（Rework Warm Session Continuation）**：同一步骤返工（`attempt > 1`）在安全前提满足时自动复用上一次尝试的运行时会话，并在续跑失败时同一 attempt 内无缝回退冷启动；
  3. **Keeper 零空窗原子 Socket 发布（Zero-Gap Atomic Socket Publish）**：通过私有临时兄弟路径 `<sock_path>.tmp.<pid>`（`0600`）绑定、活体探测与 `os.replace` 原子切换，消除 socket 绑定空窗和 unlink 竞态；
  4. **子进程风暴熔断器（Subprocess Storm Circuit Breaker）**：按进程树后代数量设高水位熔断阈值（默认 `256`），及时终止失控的 fork/子进程风暴并上报明确原因 `process_storm`。
- **相关：** [Agent 系统架构](../agent-system.md)；[任务引擎可靠性 RFC](engine-reliability-v0.zh-CN.md)；[热升级 RFC](hot-upgrade-v0.zh-CN.md)。

---

## 1. 背景与问题

Looper 在单机长期无人值守运行（尤其是 macOS 开发机与单宿主机场景）下，存在四类典型可靠性与效率问题：

1. **休眠导致的超时误杀**：macOS 笔记本合盖或系统休眠期间，依赖墙钟或包含休眠时间的计时器会导致运行中或等待中的 Worker 唤醒后立刻触发超时终止。
2. **返工冷启动成本高**：Reviewer 打回或重试进入 `attempt > 1` 时，Worker 每次都以全新冷会话重启，需要重新读取代码上下文与建立工作状态，既浪费 token 也拖慢收敛；但盲目续跑又面临会话失效、工作区变化、账号轮换或会话损坏的风险。
3. **Keeper Unix Socket 发布存在竞态空窗**：`KeeperServer.start()` 直接在目标路径绑定并随后 `os.chmod(0o600)`，在绑定/权限设置/清理旧文件之间存在瞬时权限暴露或文件空窗，且缺少针对活体 Keeper 的防覆盖保护。
4. **子进程风暴缺乏熔断**：Worker 执行命令若意外触发递归 fork 或失控子进程风暴，仅靠总超时或人工介入才能止损，可能拖垮单机进程表与内存。

### 设计目标与非目标

**目标：**
- 所有增强默认安全、低开销，不破坏现有测试与单步冷启动路径；
- 严格遵循无事件循环阻塞（异步函数内不直接执行同步文件/子进程 I/O，通过 `asyncio.to_thread` 卸载）、不新增 `asyncio.wait_for`、零硬编码模型名（RFC 0001）以及 Keeper 模块导入隔离约束；
- 每个失败/降级分支具备可观测字段（`metadata.rework_resume`、`metadata.process_storm`、结构化活动日志与明确错误码）。

**非目标：**
- 不跨不同步骤、不同工作目录、不同运行时或不同 Profile 复用会话；
- 不改变 Planner 调度协议或数据库表结构（零 schema migration）；
- 不替代操作系统级 cgroup/sandbox 隔离（风暴熔断作为应用层快速止损兜底）。

---

## 2. 方案设计

### 2.1 清醒时钟（`looper/agents/awake_clock.py`）

#### 机制选择
- **macOS（`sys.platform == "darwin"`）**：通过 `ctypes` 加载 `/usr/lib/libSystem.B.dylib`（兜底 `ctypes.CDLL(None)`）调用 `clock_gettime_nsec_np(8)`，对应 `CLOCK_UPTIME_RAW`（值为 `8`）。该时钟严格在系统睡眠/合盖期间暂停，且不受 NTP 校时影响（区别于墙钟与持续前进的连续时钟）。
- **Linux 及其他平台 / 调用不可用兜底**：`clock_gettime_nsec_np` 不可用或返回 `0` 时，平滑回退到 `time.monotonic()`（Linux `CLOCK_MONOTONIC` 在挂起期间亦不前进）。

#### 接口设计
- `CLOCK_UPTIME_RAW = 8`
- `awake_monotonic() -> float`：返回以秒为单位的清醒单调时钟值。
- `SleepAwareDeadline(timeout_seconds: float, *, clock: Callable[[], float] = awake_monotonic)`：
  - 构造时校验非 `NaN`（负数归零为立即到期），记录 `started = clock()` 与 `deadline = started + timeout`；
  - `.elapsed() -> float`：已消耗的清醒秒数（下界 `0.0`）；
  - `.remaining() -> float`：剩余清醒秒数（下界 `0.0`）；
  - `.expired() -> bool`：`clock() >= deadline`。

#### 与 `WorkerPool` 集成及测试兼容性
- `looper/agents/tiers/worker.py` 提供 `_awake_monotonic()` 适配层：当检测到 `worker.time` 或 `worker.time.monotonic` 被测试 monkeypatch 时自动委托给被替换的 `time.monotonic()`，否则调用 `awake_monotonic()`。
- `_consume_once` 的总运行截止时间与等待检查计时器（`waiting_deadline`）、`_flush_reminder` 的频率间隔均切换为 `SleepAwareDeadline` / `_awake_monotonic()`，确保所有既有单测无需修改即可通过。

---

### 2.2 Worker 返工温启动续跑与自动冷回退（`looper/agents/tiers/worker.py`）

#### 续跑资格判定（纯函数）
新增 `resolve_rework_resume_session(previous_attempts, *, runtime_type, profile_id, workspace_dir, resume_args_fn) -> str | None`：

1. 仅检查同一步骤**紧邻上一次** Worker 尝试（支持升序列表取末项，或按 `attempt` 号取最大值）；
2. 必须全部满足以下条件才返回非空 `session_id`：
   - 记录了非空字符串 `session_id`；
   - `workspace_dir`（规范化路径后）与本次一致；
   - `runtime_type` 与本次一致；
   - `profile_id` 非空且与本次一致；
   - 上一次尝试**未发生**账号轮换（`account_rotated` / `provider_pool_failover` / `pool_account_rotated`）或会话损坏（`session_corrupt` / 续跑错误文本 / `login`、`rate_limit`、`profile` 失败原因）；
   - `resume_args_fn(session_id)` 可正常调用且返回非空参数序列（例如 `AcpRuntime` 抛出 `RuntimeUnsupported` 时自动返回 `None`）。

#### 执行流程与冷回退状态机

```
attempt > 1 (non-verify, non-hosted, non-steer, non-verification)
  │
  ├─ 查询同步骤历史尝试（payload.previous_attempts 或 db_step_attempts.previous_worker_attempts）
  ├─ resolve_rework_resume_session(...)
  │     ├─ None ──► 普通冷启动（无 rework_resume 标记）
  │     └─ prev_session_id
  │           ├─ 组装续跑命令（_apply_resume_args）+ 精简返工增量提示前缀
  │           ├─ 记录 metadata.rework_resume = "resumed"
  │           └─ 启动进程
  │                 ├─ 正常产出/进展 ──► 结束返回结果
  │                 └─ 0 model_events 非零退出 / 启动失败 / 命中会话丢失或损坏错误
  │                       └─ 同一 attempt 内自动清场并冷启动重试
  │                             ├─ 去掉 resume_args，恢复完整冷启动 prompt
  │                             └─ 记录 metadata.rework_resume = "fallback_fresh"
```

#### 边界与安全兜底
- `attempt == 1`、Reviewer（`is_verify=True`）、`verification=True`、hosted 运行时、app-server 模式的 steer 运行时不触发 CLI 返工续跑。
- 历史尝试查询是 best-effort：DB 不可用或无记录时静默降级为冷启动，绝不阻断任务执行。
- 一旦续跑进程产生了模型进展（`model_events > 0`）且未出现会话续跑错误，后续普通失败不会触发冷回退，避免重复执行已产生副作用的工作。
- 仅最多回退一次（由 `rework_resume_fallback` 布尔标志保证），避免死循环。

---

### 2.3 Keeper 零空窗原子 Socket 发布（`looper/agents/keeper/server.py`）

#### 发布流程
将 `KeeperServer.start()` 中的 socket 绑定抽离为同步辅助函数 `_bind_socket_atomically(path: Path) -> socket.socket`，通过 `await asyncio.to_thread(...)` 在事件循环外执行：

1. **路径长度前置校验**：若 `len(os.fsencode(path)) > SOCKET_PATH_MAX`（103 字节），立即抛出 `OSError("socket path too long")`，保持既有启动失败契约；
2. **临时兄弟路径构造**：默认 `<sock_path>.tmp.<pid>`；若因目标路径接近 103 字节导致临时路径超长，回退到同目录短兄弟名 `.k<pid>`，仍超长则报错；
3. **私有绑定与监听**：清理同 PID 残留临时路径后，创建 `AF_UNIX/SOCK_STREAM` socket，`bind(tmp_path)`、`os.chmod(tmp_path, 0o600)`、`listen(128)`、`setblocking(False)`；
4. **活体 Keeper 探测**：在覆盖 `sock_path` 前通过短超时非阻塞/0.2s 连接探测 `_is_socket_live(path)`：
   - 若连接成功或 `TimeoutError`/`EAGAIN`（活体监听中），关闭临时 socket、删除 `tmp_path` 并抛出 `OSError(errno.EADDRINUSE, ...)`，绝不抢占活体 Keeper；
   - 若 `ConnectionRefusedError` / `FileNotFoundError`（残留死 socket 或不存在），继续发布；
5. **原子替换**：执行 `os.replace(tmp_path, path)`，调用方要么看到旧节点，要么看到已监听且权限 `0600` 的新节点，零空窗、无 unlink 竞态；
6. **错误清理**：上述任一步失败都在 `except` 中关闭临时 socket 并 `tmp_path.unlink(missing_ok=True)`；若随后 `asyncio.start_unix_server(..., sock=sock)` 失败，同样关闭 socket 并清理已发布路径。

#### 导入隔离约束
`keeper/server.py` 仅新增标准库 `errno`、`socket` 模块级导入，严格满足 `tests/test_keeper_imports.py` 与 `tests/test_async_file_io_ratchet.py`。

---

### 2.4 子进程风暴熔断器（`looper/agents/proc_tree.py` + `looper/agents/tiers/worker.py`）

#### 计数与守卫原语
在 `looper/agents/proc_tree.py` 新增：
- `DEFAULT_MAX_DESCENDANTS = 256`
- `count_descendants(root_pid: int, *, table: Table | None = None) -> int`：
  - 复用 `_snapshot()` 与 `_tree(_Orphan(root_pid), table, {})`（同时覆盖子孙进程与进程组成员），剔除 `root_pid` 本身；
  - `root_pid <= 0`、快照失败或根进程已退出时返回 `0`。
- `ProcessStormGuard(max_descendants: int = 256, *, counter: Callable[[int], int] | None = None)`：
  - 构造校验 `max_descendants` 为正整数（拒绝 `bool` 与 `< 1`）；
  - `check(root_pid: int) -> tuple[bool, int]` 返回 `(count > max_descendants, count)`。

#### Worker 监控集成
- `WorkerConfig` 新增可选参数 `max_descendants: int | None = 256`、`storm_check_interval: float = 5.0`（设为 `None` 或 `<= 0` 可关闭）。
- 在 `WorkerPool._consume_once` 中，对非 hosted 且具备有效 `handle.pid` 的运行挂载后台巡检协程：
  - 每 `storm_check_interval` 秒通过 `await asyncio.to_thread(guard.check, pid)` 采样；短耗时运行不产生额外 `ps` 开销；
  - 触发熔断时，立刻取消输出读取任务，由现有异常清理路径调用 `handle.end()`（内部通过 `proc_tree.end` 递归 `SIGTERM -> SIGKILL` 清理整棵进程树）；
  - 记录 `metadata.process_storm`（含 `reason: "process_storm"`、`pid`、`descendants`、`limit`）与错误活动日志，置 `ctx.fallback_reason = None` 禁止触发备用 Profile 重试，返回带 `failure="process_storm"` 的失败结果。

---

## 3. 验收标准与验证计划

1. **清醒时钟（`tests/test_awake_clock.py`）**：
   - 验证 macOS 下 `awake_monotonic()` 调用 `CLOCK_UPTIME_RAW` 且单调递增；模拟休眠冻结时 `SleepAwareDeadline` 剩余时间不扣减、不提前过期；
   - 验证非 macOS 平台与 `clock_gettime_nsec_np` 失败/返回 `0` 时的 `time.monotonic()` 回退；
   - 验证 `worker._awake_monotonic()` 与既有 `worker.time` / `worker.time.monotonic` monkeypatch 测试完全兼容。
2. **返工续跑与冷回退（`tests/test_worker_rework_resume.py`）**：
   - 覆盖 `resolve_rework_resume_session` 全部匹配/拒绝分支（同工作区/不同工作区、同运行时/不同运行时、同 Profile/不同 Profile、空 session、账号轮换、会话损坏、`RuntimeUnsupported`、`claude-code`/`codex`/`agy`）；
   - 端到端验证 `WorkerPool` 返工成功续跑（注入 `resume_args` + 增量提示 + `metadata.rework_resume = "resumed"`），以及续跑 0 进展非零退出/会话丢失错误时自动在同一 attempt 内回退冷启动（无 `resume_args` + 完整提示 + `metadata.rework_resume = "fallback_fresh"`）。
3. **Keeper 原子 Socket 发布（`tests/test_keeper_atomic_socket.py`）**：
   - 验证发布后权限为 `0600`、无残留 `.tmp.<pid>`；
   - 验证覆盖死 socket 无空窗且客户端可正常建连；
   - 验证存在活体监听者时拒绝覆盖（`EADDRINUSE`）并清理临时文件；
   - 验证绑定异常与超长路径均正确报错且不遗留临时文件。
4. **子进程风暴熔断（`tests/test_proc_tree_storm.py`）**：
   - 验证 `count_descendants` 在模拟进程表与真实子进程树上的计数准确性；
   - 验证 `ProcessStormGuard` 边界条件（`== limit` 放行，`> limit` 触发）；
   - 验证 `WorkerPool` 触发风暴时经 `proc_tree` 终止进程树、上报 `process_storm` 并禁止 Profile 降级重试。
5. **回归与护栏**：
   - 回归 `test_keeper_protocol.py`、`test_kept_run_dirs.py`、`test_keeper_imports.py`、`test_cursor_retry.py`、`test_worker_waiting.py`、`test_worker_interrupted_hint.py`、`test_async_file_io_ratchet.py`、`test_asyncio_wait_for_ratchet.py`、`test_changelog_fragment_check.py`。
