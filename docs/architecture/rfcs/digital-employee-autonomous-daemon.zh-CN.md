# Digital Employee Autonomous Maintenance Daemon（自治维护守护进程）

> 状态：Implemented
> 目标：为数字员工提供零 LLM、零告警噪声的常驻后台自治维护能力：每 15 分钟执行一次 `HEARTBEAT_OK` 工作账本 SLA 巡检，每 24 小时执行一次确定性、可撤销的工作便签整理（`ScratchpadTidy`），并在 `looper serve` 中自动运行且独立于旧版 `ledger.enabled` 开关。

---

## 1. 背景与目标

数字员工已具备两项确定性、零模型调用（符合 RFC 0001）的维护原语：

1. **Work-Ledger `HEARTBEAT_OK` 巡检**（`looper/agents/ledger_heartbeat.py`）：扫描活跃工作账本条目（`open` / `blocked` / `waiting_external` / `pending` / `in_progress`），按 `due_at` 或默认 24 小时 SLA 判定违约；零违约时返回 `HEARTBEAT_OK` 且 `notify=False`。
2. **零工具工作便签整理与撤销**（`looper/agents/trust_graduation.py` + `looper/db/digital_employee_autonomy.py`）：对 `manager_scratchpad_entries` 执行确定性去重、过期归档与容量上限裁剪，严格保护 `pinned=True` 条目，并通过 `tidy_batch_id` 支持一键撤销（`digital_employees.scratchpad_undo`），绝不触碰权威知识库 Vault 或 Playbooks。

此前这两项能力只能由操作员通过 API 手动触发，尚未接入常驻后台定时循环。本方案新增 `DigitalEmployeeMaintenanceDaemon` 并挂载到既有 `LedgerReconciler` 后台循环中，使 `looper serve` 开箱即具备无人值守的数字员工日常维护能力，同时保持极低运行开销与严格故障隔离。

---

## 2. 调度节奏与独立单调计时器

| 维护任务 | 常量 | 默认间隔 | 计时状态 | 触发条件 |
| --- | --- | --- | --- | --- |
| Work-Ledger SLA 巡检 | `HEARTBEAT_INTERVAL_SECONDS` | `900.0`（15 分钟） | `_last_heartbeat_mono` | 首次或距上次执行 `>= heartbeat_interval` |
| 工作便签整理 | `SCRATCHPAD_TIDY_INTERVAL_SECONDS` | `86400.0`（24 小时） | `_last_tidy_mono` | 首次或距上次执行 `>= tidy_interval` |

### 关键调度约束

- **单调时钟门控**：使用 `time.monotonic()` 计算间隔，避免系统墙钟回拨或 NTP 校时引起误触发或长暂停；`run_if_due(mono_now=..., utc_now=...)` 支持显式注入单调时间与 UTC 时间，便于确定性单元测试。
- **双任务完全解耦**：心跳巡检与便签整理各自持有独立计时器，单次 tick 内互不阻塞，也互不影响下次触发时机。
- **独立于 `ledger.enabled()`**：`LedgerReconciler._loop` 在执行 `await self.run_once()` 之后，于独立的 `try / except Exception` 块内调用 `await self._maintenance.run_if_due()`。即便旧版 `ledger.enabled` 关闭，`run_once()` 返回 `None`，数字员工维护任务依然照常执行。
- **向后兼容**：`LedgerReconciler.run_once()` 的函数签名、执行逻辑与返回值完全不变；`LedgerReconciler.__init__` 新增可选参数 `maintenance: DigitalEmployeeMaintenanceDaemon | None = None`，默认构造新实例，使 `looper serve` 零改动自动启用。

---

## 3. 核心流程设计

### 3.1 活跃数字员工发现（`_active_manager_ids`）

- 始终包含主数字员工 `"manager"`（`db_managers.DEFAULT_MANAGER_ID`）。
- 查询 `db_managers.list_managers()`，追加所有 `enabled=True` 且未软删除的 Manager ID，保持顺序并去重。
- 若数据库查询失败（包括连接池未初始化），安全降级返回 `["manager"]` 并仅在 `DEBUG` 级别记录日志。

### 3.2 `HEARTBEAT_OK` 静默快路径与 SLA 违约审计（`run_heartbeat_sweep`）

1. 遍历所有活跃 Manager，按各自作用域拉取未完结工作账本项：`db_ledger.list_items(status="open", manager_id=mgr_id, limit=db_ledger.LIST_MAX)`。
2. 复用纯函数 `ledger_heartbeat.evaluate_ledger_heartbeat(items, now=current_now, sla_hours=sla_hours)` 完成零 LLM 评估。
3. **静默快路径（`HEARTBEAT_OK`）**：
   - 当某 Manager 零逾期/零 SLA 违约时，不发送通知、不向 `ledger_heartbeat_runs` 写入空审计行（避免每 15 分钟写 96 条空记录造成表膨胀），仅记录 `DEBUG` 日志。
   - 若所有活跃 Manager 均无违约，返回：
     ```json
     {"checked": N, "overdue": 0, "outcome": "heartbeat_ok", "notify": false, "escalated": [], "run_ids": [], "managers": [...]}
     ```
4. **SLA 违约审计路径（`ESCALATED`）**：
   - 当某 Manager 存在逾期或 SLA 违约条目时，调用 `db_collab.record_ledger_heartbeat_run(...)` 持久化审计记录（`outcome="ESCALATED"`，`details` 含 `source="autonomous_daemon"`、`scanned_count`、`sla_hours`、`notify=True` 与按严重度/时长排序的 `escalated` 列表），并输出结构化 `WARNING` 日志。
   - 返回包含总扫描数 `checked`、总逾期数 `overdue`、`outcome="escalated"`、`notify=True`、`run_ids` 与完整 `escalated` 摘要。

### 3.3 24 小时零工具工作便签整理与可撤销备份（`run_scratchpad_tidy_sweep`）

1. 遍历所有活跃 Manager，调用 `db_autonomy.list_scratchpad_entries(mgr_id, include_archived=False)` 读取未归档的工作便签条目。
2. 若条目为空，跳过且不触发任何写入。
3. 调用 `trust_graduation.plan_scratchpad_tidy(entries, max_active=..., stale_days=..., now=current_now)` 生成确定性归档计划：
   - 严守 `pinned=True` 永不归档规则；
   - 按归一化 `key` 去重（保留最新条目）；
   - 归档超过 `stale_days`（默认 14 天）的陈旧未置顶条目；
   - 超出 `max_active`（默认 50 条）上限时归档最旧未置顶条目。
4. **零冗余写入与原生 Undo 备份**：
   - 若 `plan.archive_entry_ids` 为空（便签已经整洁），绝不调用 `apply_scratchpad_tidy_batch`，保持零数据库写入。
   - 仅当存在待归档条目时，调用 `db_autonomy.apply_scratchpad_tidy_batch(mgr_id, plan.archive_entry_ids, plan.batch_id)` 将条目原子标记为 `archived=true` 并绑定 `tidy_batch_id=plan.batch_id`。
   - 任意自动整理批次均可通过既有 `digital_employees.scratchpad_undo`（`trust_graduation.undo_tidy_batch(batch_id, manager_id=mgr_id)`）完整恢复。
5. 返回 `{"checked": N, "compacted": M, "archived_entries": K, "managers": [...]}`。

---

## 4. 安全边界与故障隔离

- **零模型调用（RFC 0001）**：守护模块不引用任何模型、供应商或 LLM 客户端，全部判定均为纯确定性规则。
- **超时保护**：每次 sweep 在 `asyncio.timeout(sweep_timeout)`（默认 30 秒）下运行，遵循项目规范，禁止使用 `asyncio.wait_for`。
- **连接池未就绪安全降级**：当数据库池未初始化（`PoolNotInitializedError`）或失去租约被隔离（`PoolFencedError`）时，仅以 `DEBUG` 级别记录并跳过当次执行，返回 `None`（绝不伪报 `heartbeat_ok`），避免污染单元测试日志或崩溃 `LedgerReconciler`。
- **单 Manager 隔离**：遍历多个 Manager 时，单个 Manager 的异常仅记录 `WARNING` 并跳过该实例，不影响其余 Manager 与另一条维护流水线。
- **优雅取消**：所有 `try / except` 块均显式放行 `asyncio.CancelledError`，保证 `LedgerReconciler.stop()` 快速退出。

---

## 5. 验收与测试计划

新增单元测试文件 `tests/test_digital_employee_daemon.py`，覆盖以下核心契约：

1. `HEARTBEAT_OK` 静默快路径：零逾期时返回 `outcome="heartbeat_ok"`、`overdue=0`、`notify=False` 且不调用 `record_ledger_heartbeat_run`。
2. SLA 违约审计记录：存在逾期或超 SLA 条目时返回 `outcome="escalated"`、调用 `record_ledger_heartbeat_run` 写入正确 `outcome="ESCALATED"` 与明细。
3. 24 小时工作便签整理与零冗余写入：存在重复/陈旧/超限条目时按批次归档并保留 `pinned` 条目，且返回的 `batch_id` 可完整撤销；便签已整洁时零 DB 写入。
4. 独立单调计时器门控：验证 `run_if_due` 独立遵循 15 分钟与 24 小时周期，且不受 `ledger.enabled()` 关闭影响。
5. `LedgerReconciler._loop` 故障隔离：验证维护任务抛异常或数据库池未初始化时循环不中断、`run_once()` 行为不变且 `CancelledError` 正常传播。

回归执行：
- `uv run --extra test python -m pytest tests/test_digital_employee_daemon.py tests/test_ledger*.py tests/test_changelog_fragment_check.py -v`
