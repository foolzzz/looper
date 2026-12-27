# ERD: Looper M4（v2.17.0）长期可靠性底座与安全算力外扩

- **状态**：已定稿，可供 3 条严格零文件重叠、保序演进的工程轨道直接进入编码
- **目标版本**：`v2.17.0`（M4）
- **基线提交**：`origin/main`（`52fc5c550`，当前最新已落盘迁移 `2875: embedded_browser_control`，M2 Track C 预留 `2880`，M3 占用 `2890: intelligence_loop_observability`，M4 从 `2900` 起按 `2900 / 2910 / 2920` 安全分配）
- **关联议题与既有 RFC**：
  - [热升级 v0 RFC](hot-upgrade-v0.zh-CN.md) 与 Issue `#2277`（*Service upgrade may adopt fewer kept runs than it kept when the new process starts late after a database outage*）
  - [RFC 0001 §11](../../../rfc/0001-model-uses-are-configurable.md) 与 Issue `#2294`（*Provider credentials remain visible to sandboxed agent shells*）
  - [Phase E5 工作区钩子与远程环境 RFC](phase-e5-workspace-hooks-and-remote-env-v0.zh-CN.md)（Migration `2690: workspace_env_provider`）
  - [RFC 0002: ACP-First & Warm Pool](../../../rfc/0002-acp-first-and-warm-pool.md) 与 [RFC 0003: 异步客户端适配流程](../../../rfc/0003-async-client-adaptation-workflow.md)
- **适用范围**：
  - **Track A（Migration `2900`）**：架构瘦身（Dead Path Retirement：清理无活跃依赖的旧 `Planner/Pipeline` 死分支与已归并退役的旧记忆表写路径）+ 带着在跑任务零中断热升级（`#2277`：`at-least-once persist, at-most-once apply` 事务化回执与全崩溃窗口闭环）
  - **Track B（Migration `2910`，严格先于 Track C）**：宿主机 Credential Broker 凭证隔离（`#2294`：真实 API Key / OAuth Token 永不进入子 Agent 环境、文件系统或沙箱目录，全运行时协议透传、流式 SSE 零缓冲转发与凭据自动轮换，默认开关 `credential_broker.enabled = false`）
  - **Track C（Migration `2920`，生产启用严格依赖 Track B 验收通过）**：透明跨机执行与算力卸载（Phase E5 实战化：类 Orca `--on <host>` 统一调度抽象、`looper env doctor` 一键诊断、声明式钩子远端安全沙箱执行与 Write-Ahead 孤儿实例零泄漏回收）

---

## 1. 背景、代码实证盘点与核心设计原则

### 1.1 现状实证盘点（基于 `origin/main` `52fc5c550` 源码核查）

| 能力域 | 现有代码实证 | M4 待补齐的核心缺口 |
| --- | --- | --- |
| **热升级与在跑任务交接（`#2277`）** | `looper/agents/keeper/`、`looper/agents/kept_run.py`、`looper/agents/kept_dirs.py`、`looper/agents/tiers/worker.py`（`detach_kept` L1675、`adopt` L1586、`adopt_dir` L1785）、`looper/agents/tiers/planner.py`（`_handle_work_result` L3693、`_handle_verify_result` L4000）与 `looper/agents/service.py`（`kept_before` / `adopted_at_start` 核算 L2291–L2457）已落地 S0/S1 看护进程、脱离与接管机制，并新增了 `handoff.json` 核算补偿。 | 1) **16–55ms 脱离竞态窗口**：`drain` 快照统计 `kept_before` 后，若运行在 `detach_kept` 前瞬间自然结束，Worker 发布内存总线消息 `WORK_RESULT`/`VERIFY_RESULT` 并调用 `release()` 删除运行目录；若旧控制面在 Planner 落盘前停机，发给 Planner 的总线队列在重启时被丢弃，新控制面既找不到运行目录又看不到已保存步骤结果，导致步骤被重复派发、升级报 `adopted < kept_before`；<br>2) **结果持久化与应用非原子**：Worker 结果落库与 Planner 状态推进/首批活动记录不在同一 PostgreSQL 事务中，崩溃窗口内可能出现「结果丢弃重复执行」或「半应用状态」；<br>3) **DB 失锁/不可用期间兜底与证据留存不足**：缺少统一的结果回执表与证据保留期策略，线上部署仍被迫要求「升级时无存活步骤」。 |
| **旧路径与历史记忆兼容负担** | 1) `looper/agents/live_workers.py` 已将生产默认协调模式切换为 `employee`（`DEFAULT_COORDINATOR_MODE = "employee"`），但仓库中仍保留多处旧 `Planner/Pipeline` 遗留写分支与仅由历史兼容触发的死路径；<br>2) Migration `2830`（`bot_operational_memory`）与 `looper/agents/bot_memory.py`（L380–L535 `converge_legacy`）已完成 4 层 Bot 记忆落地与历史归并，但 `looper/agents/specialist_memory_distill.py`（L824–L1125）仍持续向旧 `specialist_memories` 写入，`looper/agents/digital_employee_daemon.py`（L246–L428 `run_scratchpad_tidy_sweep`）仍周期清扫并写回旧 `manager_scratchpad_entries`。 | 1) 旧记忆双写导致状态分裂、无效 LLM/DB 开销与维护认知负担；<br>2) 直接删表会破坏 `tests/test_bridge_schema_db.py` 与历史回溯只读查询，需要一份**精确到模块/函数的只删死写分支、保留只读兼容与 schema 向后兼容**的瘦身方案。 |
| **凭证隔离（`#2294` / RFC 0001 §11）** | 1) `looper/agents/task_manager_sandbox.py`（L83–L92 `RUNTIME_ENV_CLASS`）明确标注 `ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`CLAUDE_CODE_OAUTH_TOKEN` 为 `"keep"`，导致沙箱内 Bash 可直接 `printenv` 读取明文密钥；<br>2) `looper/agents/process_confinement.py`（L59–L88 `OAUTH_KEYCHAIN_AUTHS`）为 OAuth 运行时被迫豁免 Keychain 读限制；<br>3) `looper/agents/runtimes/dsh_key_fd.cjs` 仅对无工具 DSH 做了管道传 key 缓解，未覆盖带工具会话及其他运行时；<br>4) `looper/agents/account_pool.py` 已管理多账号 OAuth 凭证与刷新逻辑，`looper/agents/llmrec/proxy.py` 已验证基于 `h11` + `httpx` 的本机 Loopback HTTP 流式代理模式。 | 1) 缺少宿主机侧统一 **Credential Broker**，导致各运行时（Claude Code / Codex / DeepSeek-DSH / Agy / Grok）仍将真实 API Key 或 OAuth Access/Refresh Token 注入子进程环境或凭证文件；<br>2) 缺少与 `(run_id, session_key, provider_id)` 强绑定的短效受限会话票据机制，无法满足本机 OS 沙箱与跨机远端执行（Track C）的零明文密钥硬安全要求。 |
| **远程执行与算力卸载（Phase E5）** | Migration `2690`（`looper/db/migrations/workspace_env_provider.py`）、`looper/db/workspace_env.py`、`looper/agents/workspace_hooks.py`、`looper/agents/env_provider.py`（`LocalDriver` / `SshDevboxDriver` / `ShellRecipeDriver`）与 `/api/v1/workspace_env/*`（5 个端点）已落地基础配置表、Write-Ahead 实例账本与 Web 设置卡片。 | 1) 缺少类 Orca 的极简 `--on <host>` 调度抽象，任务/运行仍无法透明卸载至命名 SSH host、remote DevBox、cloud workstation 或 container runner；<br>2) 缺少 `looper env doctor` 一键诊断工具（SSH、远端工具链、Credential Broker 隧道、磁盘与孤儿实例对账）；<br>3) `copy_files` / `setup_command` / `teardown_command` 目前仅运行于本机 worktree，尚未打通远端安全沙箱同步与执行；<br>4) 缺少后台定时孤儿实例清扫器（`orphan_reaper`）与失败自动回收闭环。 |

### 1.2 核心设计原则

1. **正确性不依赖瞬时内存**：步骤终态结果必须**先落 PostgreSQL 回执表，再释放看护进程目录**；应用回执与首批可见效果必须在**同一数据库事务**内原子提交（`at-least-once persist, at-most-once apply`），彻底消除控制面重启与停机窗口内的状态撕裂。
2. **安全前置（Broker Before Remote）**：严禁在没有宿主机凭证隔离的情况下把算力卸载到远端主机。**Track B 必须严格先于 Track C 完成验收**；Track C 远端执行通过 SSH 反向隧道回连宿主机 Credential Broker，确保任何真实 API Key / Refresh Token 绝不离开宿主机。
3. **瘦身不破契约（Retire Dead Writes, Keep Read & Schema Compat）**：架构瘦身只移除无活跃依赖的死写路径与冗余后台轮询，绝不删除存量历史数据表、不破坏 `test_bridge_schema_db.py` 的桥接升级结构等价性，也不破坏既有只读查询与 `bot_memories.converge_legacy` 一次性归并入口。
4. **默认关闭基线守卫（Default-Off Guard）**：
   - `hot_upgrade.transactional_receipts.enabled` 默认 `true`（纯内部可靠性增强，向后兼容既有升级协议，同时提供紧急降级开关）；
   - `credential_broker.enabled` 默认 `false`（零回归启用）；
   - `remote_execution.enabled` 默认 `false`（未显式传 `--on <host>` 或配置远端目标时 100% 保持本机路径）。
5. **严格遵守 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)、[RFC 0002](../../../rfc/0002-acp-first-and-warm-pool.md) 与 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)**：M4 三条轨道均为纯基础设施/安全/调度能力，**不新增任何未注册 LLM 模型调用点**；Credential Broker 代理层不改变任何模型默认配置或回退策略；客户端适配在服务端契约冻结后按 RFC 0003 异步分流。

---

## 2. 总体架构与三条严格保序轨道

```mermaid
flowchart TB
    subgraph TrackA["Track A: 架构瘦身 + 零中断热升级 (#2277, Migration 2900)"]
        RETIRE["Dead Path Retirement\n停用旧 specialist_memories / scratchpad 写路径\n清理无活跃依赖的旧 Planner/Pipeline 死分支"]
        RECEIPT["step_result_receipts (PG 2900)\nWorker 终态先落库 -> 释放 keeper 目录"]
        TX_APPLY["Planner 同事务原子应用\nSELECT FOR UPDATE 回执 + 更新 plan/step + 写首批活动\nat-least-once persist, at-most-once apply"]
        RECOVERY["启动扫描未应用回执重放\n+ DB 失锁强停兜底 + 14天证据保留期"]
        RECEIPT --> TX_APPLY --> RECOVERY
    end

    subgraph TrackB["Track B: 宿主机 Credential Broker (#2294, Migration 2910) — 严格先于 Track C"]
        LEASE_DB["credential_broker_leases (PG 2910)\n绑定 (run_id, session_key, provider_id)\n短效票据哈希 + 心跳续期 + 即时吊销"]
        BROKER["Host Credential Broker\nUDS (0600) + 127.0.0.1 HTTP\nh11+httpx 零缓冲 SSE 转发"]
        POOL["AccountPool & OAuth Refresh\n401/429 宿主机透明刷新/轮换\n真实密钥永不进子进程"]
        SANDBOX["OS Sandbox 协同收紧\n移除子进程明文 KEY/TOKEN 与 Keychain 豁免"]
        LEASE_DB --> BROKER
        POOL --> BROKER
        BROKER --> SANDBOX
    end

    subgraph TrackC["Track C: 透明跨机执行与算力卸载 (--on <host>, Migration 2920)"]
        HOSTS["execution_hosts & reap_audit (PG 2920)\n统一 local / ssh_devbox / container / recipe"]
        ON_HOST["类 Orca --on <host> 调度抽象\nCLI + HTTP API + RemoteExecChannel"]
        TUNNEL["SSH Reverse Tunnel (-R)\n远端仅持短效 Broker 票据回连宿主机"]
        DOCTOR["looper env doctor\nSSH / 工具链 / Broker 隧道 / 磁盘 / 孤儿对账"]
        REAPER["声明式钩子远端沙箱执行\n+ Write-Ahead 后台孤儿清扫器 (泄漏 = 0)"]
        HOSTS --> ON_HOST --> TUNNEL
        ON_HOST --> REAPER
        DOCTOR -.-> HOSTS
    end

    BROKER ==>|"严格前置验收门禁:\n子进程 0 明文密钥暴露"| TUNNEL
    RECEIPT -.->|"跨机运行同样遵守\n结果先落库回执"| ON_HOST
```

---

## 3. Track A：架构瘦身 + 在跑任务零中断热升级（`#2277`，Migration `2900`）

### 3.1 架构瘦身（Dead Path Retirement）

#### 3.1.1 盘点清单：安全清理 vs 强制保留

| 目标模块 / 表 | 现状分类 | Track A 处置策略 | 零破坏守卫 |
| --- | --- | --- | --- |
| `specialist_memories` 写路径（`looper/agents/specialist_memory_distill.py` L824–L1125 自动蒸馏写回旧表） | **已归并退役的旧记忆双写**（已由 Migration `2830` `bot_operational_memory` + `bot_memory.py` 取代） | 将写回旧表的后台自动蒸馏路径标记退役并默认短路跳过（改为写入 4 层 `bot_memories` 或直接 no-op 返回 `retired=True`）；保留表 DDL、`looper/db/specialists.py` 的只读 `SELECT` 与 `bot_memory.py::converge_legacy` 一次性归并读取。 | 不删 `specialist_memories` / `specialist_memory_revisions` 表；`test_bridge_schema_db.py` 与 `test_pipeline_sunset_employee.py` 全绿。 |
| `manager_scratchpad_entries` 定时写回（`looper/agents/digital_employee_daemon.py` L246–L428 `run_scratchpad_tidy_sweep`） | **已归并退役的旧记忆后台写循环**（已由 `bot_memory_tidy.py` 凌晨 3 点 4 层记忆 Tidy-up 取代） | 从 `digital_employee_daemon.py` 主循环移除对旧 `manager_scratchpad_entries` 的自动定时清扫写入；保留 `digital_employees.scratchpad_tidy` / `scratchpad_undo` API 路由为只读兼容或显式返回 `retired_to_bot_memory`（当无存量活跃行时），保留 `bot_memory.py::converge_legacy` 归并读取。 | 不删 `manager_scratchpad_entries` 表；既有 API schema 保持向后兼容。 |
| 旧 `Planner/Pipeline` 死分支（`looper/agents/tiers/task.py`、`looper/agents/tiers/planner.py` 中已无任何生产入口调用的旧式多阶段 Pipeline 遗留分支与废弃回退） | **无活跃生产依赖的死路径**（生产默认已是 `employee` 协调模式，显式 `coordinator_mode="planner"` 的合法任务路径仍保留） | 1) 静态引用扫描 + 运行时路径审计，移除仅由废弃配置键触发且零调用方的死分支（含废弃的旧式无回执直发兼容分支与已退役的旧室/旧管线旁路）；<br>2) **严格保留**：`coordinator_mode="planner"` 显式任务创建、续跑、审批门与 `tests/conftest.py` 既有测试夹具行为，不修改 `LOOPER_DEFAULT_COORDINATOR_MODE`。 | 全部 `tests/test_pipeline_sunset_employee.py`、`tests/test_session_prompt_snapshots.py`、`tests/fixtures/work_mode_off.json` 冻结快照零变动。 |

#### 3.1.2 瘦身落地门禁

- 新增静态回归测试 `tests/test_dead_path_retirement.py`：
  1. 断言 `digital_employee_daemon` 不再调度 `run_scratchpad_tidy_sweep` 写入旧 `manager_scratchpad_entries`；
  2. 断言 `specialist_memory_distill` 在默认配置下不向 `specialist_memories` 产生新写入，且 `bot_memory.converge_legacy` 仍可幂等读取历史行；
  3. 断言所有存量旧表在 `ensure_schema()` 后完整存在，满足 `test_bridge_schema_db.py`。

---

### 3.2 带着在跑任务零中断热升级（`#2277` 根治方案）

#### 3.2.1 `#2277` 根因精确还原（基于源码与线上日志实证）

在现有 `v2.16.0` 实现中，热升级存在三条致命竞态链：

1. **快照与脱离的时间差（16–55ms 竞态）**：`service.py:2351` 在最后一次 `drain_status` 快照读取 `keepable == True` 的运行数记为 `kept_before`；约 16–55ms 后控制面收到 `SIGTERM` 执行 `worker_pool.detach_kept()`（`worker.py:1675`）。在这短短数十毫秒内，若运行自然完成并离开 `KeptRunState.ATTACHED`，`detach_kept` 不再将其写入 `detach.json`，随后清理逻辑调用 `KeptRun.release()` 删除运行目录。
2. **内存总线队列丢失结果**：Worker 完成时通过 `bus.publish(WORK_RESULT / VERIFY_RESULT)`（`worker.py:2562`）发给 Planner。然而 `MessageBus` 对发往 Planner 的队列**不在重启时重放**（见热升级 RFC §2.2）。若旧控制面在 Planner 执行 `_handle_work_result`（`planner.py:3693`）并落库之前退出，该结果永久丢失，但运行目录已被 `release()` 删掉。
3. **非原子状态推进与重启重复派发**：新控制面启动后，`kept_dirs.scan_at_start()` 看到 `candidates=0`，数据库里步骤仍处于 `dispatched`，Planner 遂重新派发同一个步骤（重复花钱与污染 worktree），升级报告触发 P1 告警 `adopted 0 of 1 kept runs`。

#### 3.2.2 核心不变量：`At-Least-Once Persist, At-Most-Once Apply`

引入持久化回执表 `step_result_receipts`（Migration `2900`）与**两阶段事务协议**，彻底解耦「运行产出结果」与「控制面内存总线」：

```mermaid
sequenceDiagram
    participant K as Keeper (子进程常驻)
    participant W as WorkerPool (旧/新控制面)
    participant PG as PostgreSQL (唯一真相源)
    participant P as Planner (旧/新控制面)

    K-->>W: stream/data (终态 result 事件)
    Note over W,PG: 阶段 1：At-Least-Once Persist（先落库，后释目录）
    W->>PG: INSERT INTO step_result_receipts (... apply_state='persisted') ON CONFLICT (run_id, result_kind) DO NOTHING
    PG-->>W: COMMIT OK (receipt_id)
    Note over W: 只有 PG COMMIT 成功后，才允许通知 Planner 或调用 release()
    W->>P: bus.publish(WORK_RESULT / VERIFY_RESULT, receipt_id)

    Note over P,PG: 阶段 2：At-Most-Once Apply（同一 PG 事务提交回执 + 首批可见效果）
    P->>PG: BEGIN TRANSACTION
    P->>PG: SELECT ... FROM step_result_receipts WHERE receipt_id=$1 FOR UPDATE
    alt apply_state == 'applied'
        P->>PG: ROLLBACK (幂等短路，零副作用)
    else apply_state == 'persisted'
        P->>PG: 更新 task_plans / plan_steps 状态 (如 dispatched -> deciding/completed)
        P->>PG: 写入首批可见 activity_log (步骤完成进度条目)
        P->>PG: UPDATE step_result_receipts SET apply_state='applied', applied_at=now(), applied_epoch=$2
        P->>PG: COMMIT
    end
    Note over W,K: 仅在回执已 persisted 且收到确认后，延迟或按保留期清理运行目录
```

#### 3.2.3 关键代码落点与协议细节

1. **新增模块 `looper/db/step_result_receipts.py` 与 `looper/agents/step_receipts.py`**：
   - `persist_receipt(run_id, task_id, step_id, attempt_id, result_kind, record_id, producer_epoch, payload_json, payload_sha256, *, pool)`：
     - 使用 `INSERT ... ON CONFLICT (run_id, result_kind) DO NOTHING RETURNING receipt_id, apply_state`，冲突时 `SELECT` 既有行返回；
     - 幂等键为 `(run_id, result_kind)`（`result_kind IN ('work_result', 'verify_result')`），同一运行无论重放多少次仅产生一条回执。
   - `apply_receipt_in_tx(conn, receipt_id, *, epoch, apply_fn)`：
     - 在调用方开启的单个 `asyncpg` 事务内执行 `SELECT ... FROM step_result_receipts WHERE receipt_id = $1 FOR UPDATE`；
     - 若 `apply_state != 'persisted'`，立即返回 `ApplyOutcome.ALREADY_APPLIED`；
     - 调用 `apply_fn(conn, receipt)` 在同一 `conn` 上原子完成：更新 `task_plans`/`plan_steps`、保存 `step.result`、写入首批可见 `activity_log`；
     - 同事务将 `step_result_receipts.apply_state` 更新为 `'applied'`，记录 `applied_epoch = epoch` 与 `applied_at = now()`。
   - `list_pending_receipts(*, task_ids=None, pool)`：
     - 启动恢复时按 `persisted_at ASC` 拉取所有 `apply_state = 'persisted'` 的未应用回执。
2. **改造 `looper/agents/tiers/worker.py` 终态交接顺序**：
   - 在 `worker.py:2562` 发送 `WORK_RESULT`/`VERIFY_RESULT` **之前**，必须先 `await step_receipts.persist_receipt(...)`；
   - **禁止提前删目录**：在 `persist_receipt` 成功前，严禁调用 `KeptRun.release()` 删除 `.local/runs/<run_id>/`；若此时 PG 不可用导致 `persist_receipt` 失败，保留运行目录且不写不干净的 `detach.json`，将运行标记为 `clean=False` 交给 DB 恢复/启动扫描处理；
   - 将 `receipt_id` 附带在 `WORK_RESULT`/`VERIFY_RESULT` 载荷中。
3. **改造 `looper/agents/tiers/planner.py`（`_handle_work_result` L3693、`_handle_verify_result` L4000 与 `_resume`）**：
   - `_handle_work_result` / `_handle_verify_result` 统一通过 `apply_receipt_in_tx` 原子提交状态与首批可见活动记录；后续的 LLM 决策回合（`_decide`）在事务提交之后执行（即使决策回合中被重启，步骤已落入 `deciding` 状态，绝不会重派 Worker）；
   - `Planner._resume` 在 `worker_pool.adopt(step.worker_id)` **之前**，先检查数据库是否存在该 `(step.worker_id, 'work_result')` 或 `(step.reviewer_id, 'verify_result')` 的 `apply_state = 'persisted'` 未应用回执：
     - 若存在未应用回执，直接原子应用回执并推进到 `deciding`/下一步，不再尝试 `adopt` 也不重派；
     - 若回执已 `applied`，步骤早已离开 `dispatched`，直接跳过；
     - 仅当无回执且步骤仍在 `dispatched`/评审中时，才调用 `worker_pool.adopt(...)`。
4. **升级核算精确对齐（`looper/agents/service.py` 与 `looper/agents/kept_dirs.py`）**：
   - `handoff.json`（升级至 `format: 2`，向后兼容读取 `format: 1`）新增 `persisted_receipts: list[str]`（在排空至停机窗口内已落库回执并自然完成的 `run_id` 列表）；
   - `service.py` 升级校验公式升级为：
     $$\text{accounted} = \text{adopted\_at\_start} + \text{replayed\_receipts\_at\_start} + \text{finished\_with\_receipt\_before\_stop}$$
     当且仅当 $\text{accounted} < \text{kept\_before}$ 时触发 P1 告警，彻底消除「运行在 16–55ms 内正常完成却被误判丢单」与「真丢单漏报」两类误判。

#### 3.2.4 全重启崩溃窗口覆盖矩阵

| # | 崩溃 / 竞态窗口 | 传统实现后果 | M4 Track A 闭环机制 |
| --- | --- | --- | --- |
| **W1** | `drain` 快照后 16–55ms 内运行自然结束，发生在 `detach_kept` 之前 | 运行不在 `ATTACHED` 集合，`release()` 删目录，结果滞留内存总线丢失，新进程重派步骤（`#2277` 复现路径） | Worker 必须在 `release()` 前先写 `step_result_receipts (persisted)`；旧进程停机若来不及应用，新进程启动在 `adopt` 前自动重放应用该回执，0 重复派发、`handoff.json` 准确记账 |
| **W2** | `detach_kept` 正在写 `detach.json` 时子进程恰好输出最后一行 `result` | 脱离偏移滞后或竞态报错，目录状态半成品 | `detach_kept` 暂停消费后按精确 `consumed` 偏移写 `detach.json`；若已消费到 `result` 则先完成 `persist_receipt` 再标记 `FINISHING`；未消费到 `result` 则由新控制面 `adopt` 重放补读后写回执 |
| **W3** | `WORK_RESULT` 发出后、Planner 执行 `_handle_work_result` 写库前旧控制面 `SIGTERM`/`SIGKILL` | 内存总线发往 Planner 的队列重启丢弃，结果彻底丢失 | 回执已在 `step_result_receipts (apply_state='persisted')` 持久化；新控制面启动阶段扫描所有 `persisted` 回执并事务化应用 |
| **W4** | Planner 事务提交后、进程退出前重放同一 `WORK_RESULT`（或新旧重放重叠） | 可能重复写入活动记录、重复触发决策或覆盖新步骤状态 | 唯一约束 `(run_id, result_kind)` + `SELECT ... FOR UPDATE` 校验 `apply_state = 'persisted'`，已 `applied` 的回执严格零副作用短路（`at-most-once apply`） |
| **W5** | 控制面持有锁期间发生 DB 不可用 / 失锁 / 连接池断连 | 失锁后若盲目写 `detach.json` 或继续消费会导致偏移超前、双写脑裂 | 1) 失锁/DB 不可用立即进入 `fenced` 态，暂停全部运行消费并停止写 `detach.json`（仅在确认无未落库事件且 `clean=True` 时走 guarded detach，确证失锁坚决不脱离）；<br>2) 超过强停阈值（`DB_UNAVAILABLE_HARD_STOP_SEC = 60s`）仍无法确认持锁时，记录 `system_incidents` 后执行有界强停退出（exit 75），交由服务管理器在 DB 恢复后拉起新控制面接管或重放已落库回执 |
| **W6** | 升级期间排空等待过长 | 传统 `FULL` 需等待所有步骤跑完（最长 20 分钟） | 开启 `keeper = on` + 事务回执后，`looper service upgrade` 默认走 `CONTROL_PLANE` 计划：仅排空控制面回合（`--turns-timeout`，实测通常 `< 5s`），活跃 Worker/Reviewer 由 keeper 保持运行并无缝接管，真正实现有在跑步骤时的零中断热升级 |

#### 3.2.5 证据保留期与清扫策略

- **数据库回执保留期**：`step_result_receipts` 中 `apply_state = 'applied'` 的记录默认保留 **14 天**（`hot_upgrade.receipt_retention_days = 14`，可通过 `system_settings` 调整，范围 `1..90`），由每日低峰后台清理任务分批删除（单批 `LIMIT 500`）；**`apply_state = 'persisted'` 或 `'rejected'` 的记录永不自动删除**，必须经应用或人工确认后才进入保留期倒计时。
- **磁盘运行目录保留期**：已确认 `applied` 的运行目录在应用提交后异步清理；被拒绝或异常退出的目录保留于 `.local/kept-run-quarantine/`（默认保留最近 20 份，单文件截断 64 KiB，沿用 `kept_dirs.py` 现有机制）以供事后排障。

---

## 4. Track B：宿主机 Credential Broker 凭证隔离（`#2294`，Migration `2910`）— 严格先于 Track C

### 4.1 威胁模型与硬安全目标

针对 `#2294` 与 `rfc/0001` §11 暴露的缺口：
- **攻击面**：沙箱化或非沙箱化子 Agent 拥有 Bash/脚本执行能力（或可被 Prompt Injection 诱导执行 `env`、`cat /proc/self/environ`、`cat ~/.claude/.credentials.json`、读取 macOS Keychain），从而窃取长效 Provider API Key 或 OAuth Refresh Token。
- **硬安全不变量**：
  1. **零明文密钥入子进程**：开启 `credential_broker.enabled = true` 后，任何真实 `ANTHROPIC_API_KEY`、`OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`XAI_API_KEY`、`CLAUDE_CODE_OAUTH_TOKEN`、OAuth `access_token` / `refresh_token` **绝不出现**在子 Agent 进程环境变量、`argv`、临时配置文件（`settings.json` / `.mcp.json` / `auth.json`）或工作区目录中；
  2. **最小权限短效票据**：子 Agent 仅拿到宿主机签发的短效会话票据 `lcb_<32字节url_safe随机串>`，严格绑定五元组 `(run_id, session_key, provider_id, runtime_type, audience)` 与允许的上游路径白名单，不可跨 Provider、不可跨运行复用，运行结束或取消时宿主机立即吊销；
  3. **宿主机侧闭环鉴权与轮换**：真实密钥仅保存在 PostgreSQL 加密/受保护表与宿主机 Broker 进程内存中；`account_pool.py` 的 OAuth 自动刷新与多账号 429/401 故障切换完全发生在宿主机 Broker 内，子进程零感知。

### 4.2 总体架构与传输层设计（`looper/agents/credential_broker/`）

复用 `looper/agents/llmrec/proxy.py` 已验证的 `h11` + `httpx` 异步流式转发架构，但作为**独立安全组件**部署于 `looper/agents/credential_broker/`（不与可选的 `llmrec` 录制代理强耦合；若同时开启 `llmrec`，调用链为 `Child Agent -> Credential Broker -> (optional llmrec) -> Upstream Provider` 或由 Broker 内部旁路投递脱敏后的录制事件，确保录制文件也不含明文密钥）：

1. **双监听传输端点**：
   - **Unix Domain Socket（本机首选）**：`<runtime_root>/.local/broker/broker.sock`，目录权限 `0700`，套接字权限 `0600`（仅宿主用户可连）；用于支持 UDS 的原生适配器与 SSH `-R` 远端转发源端；
   - **Loopback HTTP（通用 CLI 兼容）**：`http://127.0.0.1:<ephemeral_port>`（端口持久化于 `.local/broker/broker.json`，权限 `0600`），严格仅绑定 `127.0.0.1`（绝不监听 `0.0.0.0`），所有请求强制校验 `Authorization` / `x-api-key` 票据头，拒绝任何无票据或跨 Host 请求（防御 DNS Rebinding：强制检查 `Host` 头仅允许 `127.0.0.1:<port>` 或 `localhost:<port>`）。
2. **生命周期与热升级协同**：
   - Credential Broker 作为独立轻量进程（或与 `keeper` 同生命周期级别的无状态认证代理，通过 `credential_broker_leases` 表与控制面共享票据状态）在 `CONTROL_PLANE` 热升级期间**保持存活不断连**，确保被 `keeper` 接管的在跑任务在控制面重启空窗期内仍能持续发出 LLM 请求且不丢 SSE 流。
   - **架构边界**：Broker 启动参数仅接收 `--runtime-root`、`--dsn-env`（或控制面安全本地控制通道），遵循与 `keeper` 相同的严格导入白名单，不加载业务 `tiers/` 模块。

### 4.3 短效会话票据生命周期（Migration `2910`: `credential_broker_leases`）

```text
1. 签发 (Issue):
   控制面在 Launch 准备阶段调用 broker.issue_lease(
       run_id, session_key, provider_id, runtime_type, account_id,
       allowed_upstream_host, ttl_seconds=900
   )
   -> 生成明文票据 token = "lcb_" + secrets.token_urlsafe(32)
   -> 数据库仅存 token_sha256 = sha256(token) 与元数据（不存明文票据）
   -> 内存缓存热表同步加载，将 token 作为占位 API Key 注入子进程

2. 校验与转发 (Verify & Proxy):
   子进程请求 http://127.0.0.1:<port>/v1/messages (Header: x-api-key: lcb_xxx)
   -> Broker 计算 sha256(lcb_xxx) 命中 lease
   -> 校验: state == 'active' && now() < expires_at && request_path ∈ runtime_path_allowlist
   -> 剥离入站票据头，从宿主机 SecretStore/AccountPool 解析真实凭据并注入上游头
   -> 异步流式转发至已校验的真实 upstream_base_url（禁止任意 SSRF 重定向）
   -> 异步记账: request_count += 1, last_used_at = now()

3. 心跳续期 (Renew):
   长运行由控制面/keeper 每 5 分钟批量续期活跃 run_id 的租约（单次 +900s，总上限受任务超时约束）

4. 即时吊销 (Revoke):
   运行正常结束、被取消、超时或检测到异常时，调用 broker.revoke_lease(run_id, reason)
   -> 数据库 state = 'revoked', revoked_at = now()
   -> Broker 内存热表立即驱逐，后续任何携带该票据的请求即刻返回 401 broker_lease_revoked
```

### 4.4 全主流运行时协议透传与零缓冲 SSE 转发

| 运行时 / 协议族 | 子进程看到的环境变量与配置 | Broker 剥离的占位凭据 | Broker 宿主机注入的真实凭据 | 上游路由与特殊协议处理 |
| --- | --- | --- | --- | --- |
| **Anthropic / Claude Code** | `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/r/<lease_route>`<br>`ANTHROPIC_API_KEY=<lcb_token>`（移除 `ANTHROPIC_AUTH_TOKEN`、`CLAUDE_CODE_OAUTH_TOKEN`） | `x-api-key` / `Authorization: Bearer` | API Key 账号：`x-api-key: <real_key>`；<br>OAuth 订阅账号：`Authorization: Bearer <real_oauth_access_token>`（宿主机自动刷新） | 透传 `/v1/messages`、`/v1/messages/count_tokens`；强制透传 `anthropic-version`、`anthropic-beta`、prompt caching 与 SSE `event:` / `data:` 帧 |
| **OpenAI / Codex** | `OPENAI_BASE_URL=http://127.0.0.1:<port>/r/<lease_route>/v1`<br>`OPENAI_API_KEY=<lcb_token>`（移除 `CODEX_API_KEY`、`CODEX_ACCESS_TOKEN` 及 `auth.json` 中的明文密钥） | `Authorization: Bearer` | API Key：`Authorization: Bearer <real_key>`；<br>OAuth：`Authorization: Bearer <real_access_token>` + `ChatGPT-Account-Id`（如适用） | 透传 `/v1/responses`、`/v1/chat/completions`、WebSocket/SSE 流式事件 |
| **DeepSeek / DSH** | `ANTHROPIC_BASE_URL` 或 `OPENAI_BASE_URL` 指向 Broker 路由；`DEEPSEEK_API_KEY=<lcb_token>`（开启 Broker 后不再需要 `dsh_key_fd.cjs` 向子进程传真实密钥） | `x-api-key` 或 `Authorization: Bearer` | 宿主机按 Provider 方言（`anthropic-messages` 或 `openai-chat`）注入真实 `DEEPSEEK_API_KEY` / Ark API Key | 同时支持官方 Anthropic 兼容端点与第三方 OpenAI 兼容端点，零协议翻译损耗 |
| **Agy（ACP / OAuth）** | 通过 ACP 启动参数/端点覆盖指向 Broker 本地路由，占位 Bearer 为 `<lcb_token>`；宿主机禁止向子进程挂载真实 OAuth `credentials.json` | `Authorization: Bearer` | 宿主机从 `account_pool.py` 读取 `agy-login` 最新 `access_token`，过期前 120s 宿主机自动刷新 | 透传流式 RPC/SSE 响应，对 401 触发宿主机单次刷新重试 |
| **Grok / xAI** | `XAI_BASE_URL=http://127.0.0.1:<port>/r/<lease_route>/v1`<br>`XAI_API_KEY=<lcb_token>`（移除 `GROK_CODE_XAI_API_KEY`、`GROK_AUTH`） | `Authorization: Bearer` | 宿主机注入真实 `XAI_API_KEY` 或 `grok` OAuth 令牌 | 透传 `/v1/chat/completions` 与 `/v1/responses` 流式响应 |

#### 流式响应（SSE）零缓冲转发与凭据轮换

1. **零缓冲流式转发**：
   - 使用 `httpx.AsyncClient`（启用连接池、禁用响应自动解压缓冲、禁用重定向 `follow_redirects=False` 防 SSRF）配合 `aiter_raw(chunk_size=None)`；
   - 收到上游每一个字节块后立即经 `h11` chunked transfer encoding `flush` 写入下游连接，**绝不按行拼装或缓冲整包响应**；
   - 响应头显式设置 `X-Accel-Buffering: no` 与 `Cache-Control: no-cache`；上游或下游任一侧断连时在 `<= 1s` 内联动取消对端请求，防止连接泄漏。
2. **宿主机侧透明凭据轮换（对接 `account_pool.py`）**：
   - 仅在**尚未向子进程发出任何响应字节之前**（即拿到上游 HTTP 状态码阶段）：
     - 若上游返回 `401 Unauthorized` 且为 OAuth 账号：Broker 同步触发宿主机 `account_pool.refresh_account(account_id)`，拿到新 `access_token` 后原地重试 1 次（防并发刷新风暴：按 `account_id` 加单飞锁 `asyncio.Lock`）；
     - 若上游返回 `429 Too Many Requests` 且 Provider 配置了多账号池：调用 `account_pool.rotate_on_rate_limit(provider_id, failed_account_id)` 切换健康账号并原地重试 1 次，记录 `credential_broker_audit_events (event_kind='account_rotated')`；
   - 一旦响应头已转发给子进程（200 SSE 流开始），绝不做中途重放，保持流式语义纯净。

### 4.5 与 OS 沙箱的协同收紧

当 `credential_broker.enabled = true` 时：
- `looper/agents/task_manager_sandbox.py`：
  - `RUNTIME_ENV_CLASS` 中的真实密钥变量不再由宿主机透传（子进程仅收到 `<lcb_token>`，即使被 `printenv` 打印也只是一把 15 分钟过期的受限本地代理票据，且离开宿主机网络完全无用）；
  - `credential_warning()` 检测到 Broker 已接管时不再报明文长效密钥风险；
  - `network.strictAllowlist` 仅需放行 `127.0.0.1:<broker_port>`（无需对沙箱放行上游 LLM 公网域名直连！进一步收窄数据外泄面）。
- `looper/agents/process_confinement.py`：
  - 对于通过 Broker 代理的 OAuth 运行时，可收紧 `KEYCHAIN_POLICY` 与本地凭证文件读权限，彻底消除「为了跑模型不得不让子进程读凭证文件/Keychain」的矛盾。

### 4.6 API 契约与默认关闭开关

新增独立域 `looper/agents/v1_domains/credential_broker.py`（全部 `operator_only=True`）：

| Operation ID | Path | Risk | ActionLevel | Mobile `read_only` | 说明 |
| --- | --- | --- | --- | --- | --- |
| `credential_broker.status` | `POST /api/v1/credential_broker/status` | `read` | `INSIDE` | 允许 | 查看 Broker 运行状态、监听地址、活跃租约数、近 24h 刷新/轮换/拒绝统计（绝不返回任何密钥或票据明文） |
| `credential_broker.list_leases` | `POST /api/v1/credential_broker/list_leases` | `read` | `INSIDE` | 允许 | 分页列出活跃/近期租约（仅返回 `lease_id`、`run_id`、`provider_id`、`runtime_type`、`state`、`expires_at`、`request_count`） |
| `credential_broker.revoke_lease` | `POST /api/v1/credential_broker/revoke_lease` | `write` | `MACHINE` | 拒绝 | 立即吊销指定 `lease_id` 或 `run_id` 的全部票据 |
| `credential_broker.update_config` | `POST /api/v1/credential_broker/update_config` | `write` | `MACHINE` | 拒绝 | 切换 `credential_broker.enabled`（默认 `false`）、配置默认 TTL（`60..3600s`）与 UDS/Loopback 模式 |

---

## 5. Track C：透明跨机执行与算力卸载（Phase E5 实战化 · 类 Orca `--on <host>`，Migration `2920`）

> **强制前置门禁**：Track C 允许在开发阶段基于 Track B 冻结契约进行联调，但**生产开启跨机执行（`remote_execution.enabled = true`）严格要求 Track B Credential Broker 已合入且全部安全门禁测试 100% 通过**。严禁通过 SSH 环境变量或 SCP 向远端主机拷贝真实 Provider API Key。

### 5.1 类 Orca `--on <host>` 统一调度抽象

#### 5.1.1 统一执行目标注册表（`execution_hosts`，Migration `2920`）

在既有 Migration `2690`（`project_workspace_envs` 与 `workspace_env_instances`）基础上，新增宿主机全局命名执行主机表 `execution_hosts`，屏蔽 4 种底层环境差异：

| `host_kind` | 典型场景 | 传输与执行驱动 | 凭证投递方式 |
| --- | --- | --- | --- |
| `local` | 本机默认执行 | 本地 `proc_tree` / `keeper` | 本地 Broker UDS / `127.0.0.1` |
| `ssh_devbox` | 命名 SSH 主机 / remote DevBox / cloud workstation | `ssh -o BatchMode=yes` 参数数组直调（严禁本地 shell 插值） | SSH 反向隧道 `-R 127.0.0.1:<remote_port>:127.0.0.1:<broker_port>` + 绑定 `host_id` 的短效票据 |
| `container_runner` | 本机或远端容器运行时（Docker / Podman / OCI） | `docker exec` / `podman exec` 参数数组直调 | 挂载只读 Broker UDS 或宿主机 loopback 网关 + 短效票据 |
| `recipe` | 自定义生命周期脚本托管的云端工作站 | 复用 `ShellRecipeDriver`（`create/resume/suspend/destroy`）+ 返回的 `endpoint_meta.ssh_host` | 按 `endpoint_meta` 建立 SSH 反向隧道 + 短效票据 |

#### 5.1.2 极简用户入口（CLI + API + 任务调度）

1. **CLI 统一语法**：
   - `looper env host add <name> --kind ssh_devbox --ssh-host <user@host> --remote-workdir <path>`（支持 `--kind container_runner --container-image ...` / `--kind recipe`）
   - `looper env host list` / `looper env host remove <name>`
   - `looper env doctor [--host <name>] [--project <id>] [--json]`
   - `looper env reap [--host <name>] [--stale-minutes 60] [--dry-run]`
   - 任务与运行调度参数：`--on <host>`（支持 `local`、已注册的 `<host_name>`，或在开启显式允许时通过项目默认配置自动解析）：
     - `loopercli tasks create ... --on <host>`
     - `loopercli live-workers spawn ... --on <host>`
2. **解析优先级（确定性）**：
   - 单次显式 `--on <host>` > 任务级 `execution_host_id` > 项目级 `project_workspace_envs.default_host_id` > 全局默认 `local`。
   - 当解析目标为非 `local` 且 `credential_broker.enabled == false` 时，**Fail-Closed 直接拒绝启动**并返回清晰错误 `remote_requires_credential_broker`（附修复指引：`loopercli credential-broker update-config --enabled true`），绝不降级为明文传输密钥。

### 5.2 `looper env doctor` 一键全链路诊断

新增纯诊断引擎 `looper/agents/env_doctor.py`、CLI 子命令 `looper env doctor` 与 API `POST /api/v1/workspace_env/doctor`（`risk="read"`, `operator_only=True`, `ActionLevel.INSIDE`）。单次执行严格在 30 秒内完成全部 6 项确定性探测并输出结构化 `pass / warn / fail` 报告与一键修复建议：

| 序号 | 诊断项 (`check_id`) | 确定性探测逻辑 | 失败/告警判定与修复提示 |
| --- | --- | --- | --- |
| 1 | `ssh_connectivity` | 经 `validate_ssh_host` 校验后，执行 `ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=5 <host> true` | 失败即阻断后续远端探测；输出具体退出码（密钥未授权 / HostKey 未信任 / 网络超时）与修复命令 |
| 2 | `remote_toolchain` | 单次 SSH 探针检测远端 `git --version`、`python3 --version`、`node --version` 及目标运行时 CLI 是否在 `PATH` 中 | 缺 `git` 判 `fail`；缺特定可选运行时判 `warn` 并列明缺失二进制名 |
| 3 | `broker_tunnel_e2e` | 校验宿主机 Credential Broker 健康 → 建立临时 SSH 反向隧道 `-R 127.0.0.1:0:127.0.0.1:<broker_port>` → 签发 30s 诊断专用只读票据 → 在远端请求 `GET /healthz` 验证握手并立即吊销票据 → 断言远端 `env` 中零明文 Provider Key | 确认 `AllowTcpForwarding` 开启且隧道往返延迟正常（记录 `tunnel_rtt_ms`）；若 Broker 未启用直接判 `fail`（`broker_disabled`） |
| 4 | `remote_disk_and_quota` | 远端执行 `df -Pk <remote_workdir>` 与 `df -Pi <remote_workdir>` | 可用空间 `< 5 GiB` 判 `warn`，`< 1 GiB` 或 inode 使用率 `> 95%` 判 `fail` |
| 5 | `hooks_and_sandbox_preflight` | 校验 `copy_files` 列表（数量 `<= 32`、累计体积 `<= 10 MiB`、零路径穿越、零符号链接）、`setup_command`/`teardown_command` 非空语法与超时区间（`5..1800s`） | 任何安全越界判 `fail` 并精确指向违规条目 |
| 6 | `orphan_instance_audit` | 对比 `workspace_env_instances` 中处于 `provisioning` / `ready` / `destroying` / `failed` 且无对应活跃任务的记录与远端存活状态 | 发现孤儿实例判 `warn` 并输出 `looper env reap --host <name>` 一键回收指令 |

### 5.3 声明式 `copy_files` / `setup_command` / `teardown_command` 远端安全沙箱执行

扩展 `looper/agents/workspace_hooks.py` 与 `looper/agents/env_provider.py`，将 Phase E5 本机钩子能力安全延伸至远端执行环境：

1. **受控文件同步（`copy_files` → 远端）**：
   - 宿主机侧严格复用 `workspace_hooks.copy_workspace_files` 的全部安全校验（32 文件上限、10 MiB 累计流式字节上限、逐级 `O_NOFOLLOW` 防符号链接、禁止绝对路径与 `..` 穿越）；
   - 校验通过的普通文件在宿主机内存/临时流打包为纯相对路径 `tar` 流（过滤文件模式仅保留 `0600`/`0644`/`0755`，去除 uid/gid），通过 `ssh <host> tar --no-same-owner --no-same-permissions -xf - -C <quoted_remote_workdir>` 管道直传，不落盘未校验临时文件；
   - **安全过滤**：`copy_files` 若包含高风险凭证文件名（如 `.netrc`、`id_rsa`、`.env` 中的已知 Provider Key 前缀），记录审计告警；当 `strict_no_secrets_copy = true`（跨机默认开启）时，经 `bot_memory_guardrails.check_no_secrets()` 扫描，命中明文 Provider API Key 直接拒绝同步（防止操作者无意通过 `copy_files` 绕过 Track B Broker）。
2. **远端命令沙箱执行（`setup_command` / `teardown_command`）**：
   - 远端通过 `setsid /bin/sh -c <quoted_command>` 在独立进程组启动，受 `asyncio.timeout(hook_timeout_seconds)` 约束（严禁 `asyncio.wait_for`）；
   - 超时或任务取消时，通过远端记录的 PGID 发送 `SIGTERM`（宽限 2s）→ `SIGKILL` 整组清理，并关闭 SSH 隧道进程；
   - `setup_command` 失败立即触发 **失败自动清理（Auto-Cleanup）**：自动尝试执行 `teardown_command`（不掩盖原错误）→ 调用 `reap_instance` 销毁本次创建的远端实例/临时工作区 → 将 `workspace_env_instances.state` 推进至 `destroyed`（并记录 `last_error` 与 `reap_audit`）。

### 5.4 Write-Ahead 实例账本回收升级（远端孤儿实例泄漏 = 0）

在 Migration `2690` 的 `workspace_env_instances` 基础上，通过 Migration `2920` 补齐两项防泄漏闭环：

1. **租约心跳与所有权绑定**：
   - 扩展 `workspace_env_instances`（或通过关联表 `workspace_env_instance_leases` 保持对 `2690` 原表零侵入！**推荐采用独立新表 `workspace_env_instance_leases` 避免修改存量表列，保证 `test_bridge_schema_db.py` 最简兼容**）：记录 `instance_id`、`host_id`、`owner_run_id`、`heartbeat_at`、`lease_expires_at`、`auto_reap_on_failure`、`reap_attempts`。
2. **后台定时孤儿清扫器（`looper/agents/env_reaper.py`）**：
   - 控制面启动时立即执行一次启动对账扫描，之后每 5 分钟运行一次轻量清扫：
     - 查找所有 `state IN ('provisioning', 'ready', 'failed', 'destroying')` 且「关联任务已终态/不存在」或「`lease_expires_at < now()` 且无活跃 keeper」的实例；
     - 自动触发 `reap_instance`（带指数退避重试，最多 5 次）；
     - 每次回收尝试（成功或失败）写入 `workspace_env_reap_audit`；超过 5 次仍无法回收时生成 P1 `system_incidents` 告警通知操作者人工介入，确保**静默孤儿泄漏数 = 0**。

### 5.5 Track C 新增/扩展 API 契约（`looper/agents/v1_domains/workspace_env.py` + `looper/agents/v1_domains/execution_hosts.py`）

为避免跨轨冲突，主机注册与诊断放在新建域 `looper/agents/v1_domains/execution_hosts.py`（全部 `operator_only=True`）：

| Operation ID | Path | Risk | ActionLevel | Mobile `read_only` | 说明 |
| --- | --- | --- | --- | --- | --- |
| `execution_hosts.list` | `POST /api/v1/execution_hosts/list` | `read` | `INSIDE` | 允许 | 列出已注册执行主机及最近健康状态 |
| `execution_hosts.upsert` | `POST /api/v1/execution_hosts/upsert` | `write` | `MACHINE` | 拒绝 | 新增或更新命名执行主机配置（严格校验 `ssh_host` / `remote_workdir`） |
| `execution_hosts.delete` | `POST /api/v1/execution_hosts/delete` | `write` | `MACHINE` | 拒绝 | 删除执行主机（存在活跃未回收实例时拒绝删除） |
| `execution_hosts.doctor` | `POST /api/v1/execution_hosts/doctor` | `read` | `INSIDE` | 允许 | 执行 6 项一键诊断（SSH / 工具链 / Broker 隧道 / 磁盘 / 钩子 / 孤儿对账） |
| `execution_hosts.reap_orphans` | `POST /api/v1/execution_hosts/reap_orphans` | `write` | `MACHINE` | 拒绝 | 手动触发孤儿实例扫描与回收（支持 `dry_run`） |

---

## 6. 三条严格保序架构轨道：精确文件边界与依赖关系

### 6.1 零文件重叠边界矩阵

| 轨道 | 独占新建文件 | 独占修改文件 | 严禁触碰目录/文件 |
| --- | --- | --- | --- |
| **Track A**<br>架构瘦身 + 零中断热升级<br>（`#2277`，Migration `2900`） | - `looper/db/migrations/hot_upgrade_step_receipts.py`<br>- `looper/db/step_result_receipts.py`<br>- `looper/agents/step_receipts.py`<br>- `tests/test_hot_upgrade_receipts_db.py`<br>- `tests/test_hot_upgrade_crash_windows.py`<br>- `tests/test_dead_path_retirement.py` | - `looper/agents/tiers/worker.py`（终态先落回执再释目录）<br>- `looper/agents/tiers/planner.py`（同事务应用回执 + `_resume` 优先重放）<br>- `looper/agents/kept_dirs.py`（`handoff.json` v2 记账）<br>- `looper/agents/service.py`（升级核算对齐）<br>- `looper/agents/serve.py`（启动重放未应用回执 + DB 失锁强停兜底）<br>- `looper/agents/specialist_memory_distill.py`（退役旧表自动写回）<br>- `looper/agents/digital_employee_daemon.py`（移除旧 scratchpad 自动清扫写回） | - `looper/agents/credential_broker/**`<br>- `looper/agents/task_manager_sandbox.py`<br>- `looper/agents/process_confinement.py`<br>- `looper/agents/account_pool.py`<br>- `looper/agents/env_provider.py`<br>- `looper/agents/workspace_hooks.py`<br>- `looper/agents/v1_domains/workspace_env.py` |
| **Track B**<br>宿主机 Credential Broker<br>（`#2294`，Migration `2910`） | - `looper/db/migrations/credential_broker_leases.py`<br>- `looper/db/credential_broker.py`<br>- `looper/agents/credential_broker/__init__.py`<br>- `looper/agents/credential_broker/__main__.py`<br>- `looper/agents/credential_broker/server.py`<br>- `looper/agents/credential_broker/leases.py`<br>- `looper/agents/credential_broker/upstream.py`<br>- `looper/agents/v1_domains/credential_broker.py`<br>- `tests/test_credential_broker_db.py`<br>- `tests/test_credential_broker_security.py`<br>- `tests/test_credential_broker_streaming.py` | - `looper/agents/account_pool.py`（暴露宿主机单飞刷新与 429 轮换回调）<br>- `looper/agents/task_manager_sandbox.py`（Broker 启用时收紧环境变量与网络白名单）<br>- `looper/agents/process_confinement.py`（Broker 启用时收紧 Keychain 豁免）<br>- `looper/agents/runtimes/claude_code.py`、`codex.py`、`dsh.py`、`agy.py`、`grok.py`（受 `credential_broker.enabled` 门控的票据端点注入）<br>- `looper/agents/v1_domains/__init__.py`（注册 `credential_broker` 域）<br>- `looper/components.toml`（归类 `credential_broker` 组件）<br>- `tests/operation_levels.json`、`tests/test_tool_levels.py`、`looper/agents/mobile_auth.py`<br>- `rfc/0001-model-uses-are-configurable.md`（合入时关闭 §11 `#2294` Known Gap） | - `looper/agents/tiers/worker.py`<br>- `looper/agents/tiers/planner.py`<br>- `looper/agents/kept_dirs.py`<br>- `looper/agents/service.py`<br>- `looper/agents/env_provider.py`<br>- `looper/agents/workspace_hooks.py`<br>- `looper/agents/v1_domains/workspace_env.py` |
| **Track C**<br>透明跨机执行与算力卸载<br>（`--on <host>`，Migration `2920`） | - `looper/db/migrations/remote_execution_hosts.py`<br>- `looper/db/execution_hosts.py`<br>- `looper/agents/remote_exec.py`<br>- `looper/agents/env_doctor.py`<br>- `looper/agents/env_reaper.py`<br>- `looper/agents/v1_domains/execution_hosts.py`<br>- `web/src/components/execution-hosts-panel.tsx`<br>- `web/src/components/execution-hosts-panel.test.tsx`<br>- `tests/test_remote_execution_db.py`<br>- `tests/test_env_doctor.py`<br>- `tests/test_env_reaper_db.py` | - `looper/agents/env_provider.py`（新增 `ContainerRunnerDriver`、SSH 反向隧道封装与失败自动清理）<br>- `looper/agents/workspace_hooks.py`（新增远端 `tar` 流安全同步与远端 `setsid` 命令执行）<br>- `looper/agents/task_workspaces.py`（接入 `--on <host>` 目标解析）<br>- `looper/cli.py`、`looper/loopercli.py`（新增 `looper env doctor/host/reap` 与 `--on <host>` 参数）<br>- `looper/agents/v1_domains/__init__.py`（注册 `execution_hosts` 域）<br>- `web/src/pages/project.tsx`（挂载懒加载执行主机状态卡片）<br>- `tests/operation_levels.json`、`tests/test_tool_levels.py`、`looper/agents/mobile_auth.py` | - `looper/agents/credential_broker/**`<br>- `looper/agents/kept_dirs.py`<br>- `looper/agents/service.py`<br>- `looper/agents/tiers/planner.py`<br>- `looper/agents/specialist_memory_distill.py`<br>- `looper/agents/digital_employee_daemon.py` |

> **共享注册点合并说明**：`looper/agents/v1_domains/__init__.py`、`tests/operation_levels.json`、`tests/test_tool_levels.py` 与 `looper/agents/mobile_auth.py` 为标准按行追加表；各轨道按字母序独立追加，rebase 零语义冲突。

### 6.2 严格保序依赖关系（DAG）

```mermaid
flowchart LR
    M4_ERD["M4 ERD (本 PR)"] --> TA["Track A\nMigration 2900\n架构瘦身 + 零中断热升级 (#2277)"]
    M4_ERD --> TB["Track B\nMigration 2910\n宿主机 Credential Broker (#2294)"]
    TB ==>|"硬性安全前置门禁:\nTrack B 合入且安全测试 100% 通过"| TC["Track C\nMigration 2920\n--on <host> + env doctor + 孤儿零泄漏"]
    TC -.->|"契约冻结后按 RFC 0003 评估"| CLIENTS["Desktop / iOS 轻量状态展示\n(仅只读展示 execution_host 标签)"]
```

- **Track A** 与 **Track B** 文件完全互斥，可在 M4 ERD 合入后**立即并行开工**；
- **Track C** 的纯本地建模（Migration `2920`、`execution_hosts` CRUD、`env_doctor` 非隧道项）可在 Track B 票据接口冻结后并行准备，但 **Track C 的合并与生产启用严格排在 Track B 合入并通过全部安全门禁之后**。
- **RFC 0003 客户端影响评估**：Track A（服务端热升级/瘦身）与 Track B（宿主机凭证代理）对 macOS Desktop (`desktop/`) 与 iOS (`mobile/ios/`) **无破坏性影响（跳过适配）**；Track C 新增的 `execution_host` 字段均为可选字段，旧客户端静默忽略即可，待 Track C 服务端契约冻结后按需异步派发 Desktop 只读标签展示。

---

## 7. Migration `2900 / 2910 / 2920` 完整 DDL 与 `test_bridge_schema_db.py` 兼容方案

### 7.1 Migration `2900`：`hot_upgrade_step_receipts`（Track A 独占）

- 文件：`looper/db/migrations/hot_upgrade_step_receipts.py`
- `name = "hot_upgrade_step_receipts"`，`order = pending_order = 2900`
- `_TABLES = ("step_result_receipts",)`

```sql
CREATE TABLE IF NOT EXISTS step_result_receipts (
    receipt_id          TEXT PRIMARY KEY,               -- 'srr_' || 12位小写hex
    run_id              TEXT NOT NULL
                        CHECK (char_length(btrim(run_id)) BETWEEN 1 AND 128),
    result_kind         TEXT NOT NULL
                        CHECK (result_kind IN ('work_result', 'verify_result')),
    task_id             TEXT NOT NULL
                        CHECK (char_length(btrim(task_id)) BETWEEN 1 AND 128),
    step_id             TEXT NOT NULL
                        CHECK (char_length(btrim(step_id)) BETWEEN 1 AND 128),
    attempt_id          TEXT NULL,
    record_id           BIGINT NULL,
    producer_epoch      BIGINT NOT NULL DEFAULT 0 CHECK (producer_epoch >= 0),
    payload_json        JSONB NOT NULL DEFAULT '{}'::jsonb
                        CHECK (jsonb_typeof(payload_json) = 'object'),
    payload_sha256      TEXT NOT NULL
                        CHECK (char_length(payload_sha256) = 64),
    apply_state         TEXT NOT NULL DEFAULT 'persisted'
                        CHECK (apply_state IN ('persisted', 'applied', 'rejected')),
    applied_epoch       BIGINT NULL CHECK (applied_epoch IS NULL OR applied_epoch >= 0),
    applied_at          TIMESTAMPTZ NULL,
    reject_reason       TEXT NOT NULL DEFAULT '',
    persisted_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at          TIMESTAMPTZ NULL,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (run_id, result_kind),
    CHECK ((apply_state = 'applied') = (applied_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_pending
    ON step_result_receipts (persisted_at ASC)
    WHERE apply_state = 'persisted';

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_task_step
    ON step_result_receipts (task_id, step_id, persisted_at DESC);

CREATE INDEX IF NOT EXISTS idx_step_result_receipts_applied_retention
    ON step_result_receipts (applied_at ASC)
    WHERE apply_state = 'applied';
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS step_result_receipts;
```

### 7.2 Migration `2910`：`credential_broker_leases`（Track B 独占）

- 文件：`looper/db/migrations/credential_broker_leases.py`
- `name = "credential_broker_leases"`，`order = pending_order = 2910`
- `_TABLES = ("credential_broker_leases", "credential_broker_audit_events")`

```sql
CREATE TABLE IF NOT EXISTS credential_broker_leases (
    lease_id                TEXT PRIMARY KEY,           -- 'cbl_' || 12位小写hex
    token_sha256            TEXT NOT NULL UNIQUE
                            CHECK (char_length(token_sha256) = 64),
    run_id                  TEXT NOT NULL
                            CHECK (char_length(btrim(run_id)) BETWEEN 1 AND 128),
    session_key             TEXT NOT NULL DEFAULT '',
    provider_id             TEXT NOT NULL
                            CHECK (char_length(btrim(provider_id)) BETWEEN 1 AND 128),
    account_id              TEXT NULL,
    runtime_type            TEXT NOT NULL
                            CHECK (char_length(btrim(runtime_type)) BETWEEN 1 AND 64),
    audience                TEXT NOT NULL DEFAULT 'local'
                            CHECK (audience IN ('local', 'sandbox', 'remote_tunnel')),
    host_id                 TEXT NULL,
    allowed_upstream_host   TEXT NOT NULL
                            CHECK (char_length(btrim(allowed_upstream_host)) BETWEEN 1 AND 255),
    state                   TEXT NOT NULL DEFAULT 'active'
                            CHECK (state IN ('active', 'revoked', 'expired')),
    request_count           BIGINT NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    issued_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at            TIMESTAMPTZ NULL,
    expires_at              TIMESTAMPTZ NOT NULL,
    revoked_at              TIMESTAMPTZ NULL,
    revoke_reason           TEXT NOT NULL DEFAULT '',
    CHECK (expires_at > issued_at),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_credential_broker_leases_run_state
    ON credential_broker_leases (run_id, state);

CREATE INDEX IF NOT EXISTS idx_credential_broker_leases_active_expiry
    ON credential_broker_leases (expires_at ASC)
    WHERE state = 'active';

CREATE TABLE IF NOT EXISTS credential_broker_audit_events (
    event_id        TEXT PRIMARY KEY,                   -- 'cba_' || 12位小写hex
    lease_id        TEXT NULL REFERENCES credential_broker_leases(lease_id) ON DELETE SET NULL,
    run_id          TEXT NOT NULL DEFAULT '',
    provider_id     TEXT NOT NULL DEFAULT '',
    event_kind      TEXT NOT NULL
                    CHECK (event_kind IN (
                        'issued',
                        'renewed',
                        'revoked',
                        'oauth_refreshed',
                        'account_rotated',
                        'rejected_invalid_token',
                        'rejected_expired',
                        'rejected_scope_violation',
                        'rejected_ssrf_blocked'
                    )),
    detail_json     JSONB NOT NULL DEFAULT '{}'::jsonb
                    CHECK (jsonb_typeof(detail_json) = 'object'),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_credential_broker_audit_kind_time
    ON credential_broker_audit_events (event_kind, created_at DESC);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS credential_broker_audit_events;
DROP TABLE IF EXISTS credential_broker_leases;
```

### 7.3 Migration `2920`：`remote_execution_hosts`（Track C 独占）

- 文件：`looper/db/migrations/remote_execution_hosts.py`
- `name = "remote_execution_hosts"`，`order = pending_order = 2920`
- `_TABLES = ("execution_hosts", "workspace_env_instance_leases", "workspace_env_reap_audit")`

```sql
CREATE TABLE IF NOT EXISTS execution_hosts (
    host_id                 TEXT PRIMARY KEY,           -- 'eh_' || 12位小写hex
    name                    TEXT NOT NULL UNIQUE
                            CHECK (char_length(btrim(name)) BETWEEN 1 AND 64),
    host_kind               TEXT NOT NULL
                            CHECK (host_kind IN ('local', 'ssh_devbox', 'container_runner', 'recipe')),
    ssh_host                TEXT NOT NULL DEFAULT '',
    remote_workdir          TEXT NOT NULL DEFAULT '',
    container_image         TEXT NOT NULL DEFAULT '',
    recipe_config_json      JSONB NOT NULL DEFAULT '{}'::jsonb
                            CHECK (jsonb_typeof(recipe_config_json) = 'object'),
    broker_tunnel_required  BOOLEAN NOT NULL DEFAULT true,
    max_concurrent_runs     INTEGER NOT NULL DEFAULT 4 CHECK (max_concurrent_runs BETWEEN 1 AND 64),
    enabled                 BOOLEAN NOT NULL DEFAULT true,
    last_doctor_status      TEXT NOT NULL DEFAULT 'unknown'
                            CHECK (last_doctor_status IN ('unknown', 'pass', 'warn', 'fail')),
    last_doctor_at          TIMESTAMPTZ NULL,
    last_doctor_json        JSONB NOT NULL DEFAULT '{}'::jsonb
                            CHECK (jsonb_typeof(last_doctor_json) = 'object'),
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS workspace_env_instance_leases (
    instance_id             TEXT PRIMARY KEY
                            REFERENCES workspace_env_instances(instance_id) ON DELETE CASCADE,
    host_id                 TEXT NULL REFERENCES execution_hosts(host_id) ON DELETE SET NULL,
    owner_run_id            TEXT NULL,
    broker_lease_id         TEXT NULL,
    heartbeat_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    lease_expires_at        TIMESTAMPTZ NOT NULL,
    auto_reap_on_failure    BOOLEAN NOT NULL DEFAULT true,
    reap_attempts           INTEGER NOT NULL DEFAULT 0 CHECK (reap_attempts >= 0),
    last_reap_attempt_at    TIMESTAMPTZ NULL,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_workspace_env_leases_expiry
    ON workspace_env_instance_leases (lease_expires_at ASC);

CREATE TABLE IF NOT EXISTS workspace_env_reap_audit (
    audit_id        TEXT PRIMARY KEY,                   -- 'wra_' || 12位小写hex
    instance_id     TEXT NOT NULL
                    CHECK (char_length(btrim(instance_id)) BETWEEN 1 AND 64),
    host_id         TEXT NULL,
    trigger_reason  TEXT NOT NULL
                    CHECK (trigger_reason IN (
                        'task_finished',
                        'setup_failed_auto_cleanup',
                        'lease_expired_orphan',
                        'operator_manual',
                        'startup_reconcile'
                    )),
    outcome         TEXT NOT NULL
                    CHECK (outcome IN ('destroyed', 'failed', 'already_gone')),
    duration_ms     INTEGER NOT NULL DEFAULT 0 CHECK (duration_ms >= 0),
    error_summary   TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_workspace_env_reap_audit_instance_time
    ON workspace_env_reap_audit (instance_id, created_at DESC);
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS workspace_env_reap_audit;
DROP TABLE IF EXISTS workspace_env_instance_leases;
DROP TABLE IF EXISTS execution_hosts;
```

### 7.4 `test_bridge_schema_db.py` 五项硬不变量兼容方案

1. **Fresh DDL 与 Upgrade DDL 字节等价**：三个迁移模块的 `apply(conn, *, sql, state) -> bool` 均直接执行各自同一份 `fresh_ddl` 常量并插入 `schema_migrations (name)`，确保历史桥接库升级后 `structure(conn)` 与全新库 100% 等价且与 `LC_COLLATE` 无关；
2. **零序列漂移（`sequence_state` 兼容）**：全部 6 张新表均采用确定性前缀 `TEXT PRIMARY KEY`（`srr_*` / `cbl_*` / `cba_*` / `eh_*` / `wra_*` 及 `instance_id`），**不引入任何 `SERIAL`/`BIGSERIAL` 序列**，也不在迁移中插入种子数据；
3. **零修改存量表结构**：不删除、不改列 `specialist_memories`、`manager_scratchpad_entries`、`workspace_env_instances`、`tasks`、`task_plans` 等存量表，避免桥接升级约束差异与降级风险；
4. **`pending(conn)` 严格只读幂等**：仅逐表查询 `SELECT to_regclass($1) IS NOT NULL`，不产生副作用，满足 `witness(conn)` 与 `structure(conn)` 双不变断言；
5. **返回类型与迁移序守卫**：每个 `apply` 显式标注 `-> bool`，迁移序 `2900 / 2910 / 2920` 严格递增且高于 M3 占用的 `2890`，无跨轨外键耦合（`workspace_env_instance_leases.broker_lease_id` 故意不建跨迁移外键，允许独立回滚）。

---

## 8. 受影响冻结快照、默认关闭开关与安全/混沌测试清单

### 8.1 默认关闭开关矩阵（`system_settings`）

| 开关键 | 默认值 | 关闭时行为保证 |
| --- | --- | --- |
| `credential_broker.enabled` | `false` | 所有运行时保持既有凭据注入路径与 OS 沙箱行为，不启动 Broker 监听，零回归 |
| `remote_execution.enabled` | `false` | 拒绝非 `local` 的 `--on <host>` 调度请求，100% 沿用本机执行与既有 Phase E5 行为 |
| `hot_upgrade.transactional_receipts.enabled` | `true`（可降级为 `false`） | 默认开启事务化回执防 `#2277`；紧急置 `false` 时退回旧内存总线投递路径 |

### 8.2 受影响冻结快照与契约测试清单

- **Prompt 与默认关闭冻结快照**：
  - `tests/test_session_prompt_snapshots.py`
  - `tests/fixtures/manager_surfaces_off.json`、`tests/fixtures/work_mode_off.json`
  - `tests/test_task_drafts_db.py::test_work_mode_off_freeze`
- **Schema、权限、API 与棘轮测试**：
  - `tests/test_schema_migration_registry.py`、`tests/test_bridge_schema_db.py`
  - `tests/test_api_v1_document.py`、`tests/operation_levels.json`、`tests/test_tool_levels.py`、`tests/test_mobile_auth.py`
  - `tests/test_pipeline_sunset_employee.py`、`tests/test_task_manager_sandbox.py`
  - `tests/test_model_uses.py`、`tests/test_model_launch_ratchet.py`、`tests/test_model_use_launch_sites.py`
  - `tests/test_gate_pagination_browser.py`（Track C 前端面板严格按需懒加载，不新增全局启动请求）
  - `tests/test_asyncio_wait_for_ratchet.py`、`tests/test_async_file_io_ratchet.py`、`scripts/ci/check_changelog_fragment.py`

### 8.3 安全与混沌测试清单（各轨道必过）

| 轨道 | 测试文件 | 必测安全 / 混沌场景 |
| --- | --- | --- |
| **Track A** | `tests/test_hot_upgrade_receipts_db.py`<br>`tests/test_hot_upgrade_crash_windows.py`<br>`tests/test_dead_path_retirement.py` | 1. **#2277 竞态复现与回归**：在 `drain` 快照与 `detach_kept` 之间精确触发 Worker 结束（模拟 16–55ms 窗口），验证 `step_result_receipts` 已落盘、新控制面启动重放应用 1 次、步骤零重复派发、`accounted == kept_before`；<br>2. **同事务原子性注入故障**：在 Planner 写 `activity_log` 处注入异常，验证 `task_plans` 与 `step_result_receipts.apply_state` 整体回滚，重试后可完整成功；<br>3. **幂等重放**：同一 `receipt_id` 并发投递 5 次，断言仅应用 1 次、活动日志仅 1 条；<br>4. **DB 不可用混沌演练（h3 场景）**：关闭 PG 端口触发失锁，验证旧控制面进入 `fenced`、不写不干净 `detach.json`、超时强停退出 75，DB 恢复后新控制面 100% 恢复且无重复执行；<br>5. **死路径退役验证**：旧 `specialist_memories`/`manager_scratchpad_entries` 零新写入且只读兼容与 `converge_legacy` 正常。 |
| **Track B** | `tests/test_credential_broker_db.py`<br>`tests/test_credential_broker_security.py`<br>`tests/test_credential_broker_streaming.py` | 1. **子 Agent Shell 零明文密钥证明（核心验收）**：在真实子进程（含沙箱化 Bash）内执行 `env`、`printenv`、`cat /proc/self/environ`（Linux）/ `ps eww` 及扫描工作区与临时配置目录，断言真实 API Key 与 OAuth Access/Refresh Token 出现次数 **= 0**；<br>2. **票据越权与吊销测试**：跨 `provider_id`、伪造 `Host` 头（DNS Rebinding）、SSRF 重定向至内网元数据地址（`169.254.169.254`）、过期票据与已吊销票据 100% 返回 `401`/`403`；<br>3. **全运行时协议与零缓冲 SSE**：使用本地替身上游验证 Anthropic / OpenAI / DeepSeek(DSH) / Agy / Grok 5 类流式 SSE 逐帧透传（验证首 chunk 到达时间 `< 5ms` 附加延迟、非整体缓冲）；<br>4. **宿主机透明刷新与轮换**：模拟上游返回 401（OAuth 过期）与 429（多账号池限流），验证宿主机单飞刷新/切号后子进程无感成功，且子进程全程未见新旧真实令牌。 |
| **Track C** | `tests/test_remote_execution_db.py`<br>`tests/test_env_doctor.py`<br>`tests/test_env_reaper_db.py` | 1. **Broker 前置硬门禁**：`credential_broker.enabled = false` 时调用 `--on <remote_host>` 必须 Fail-Closed 拒绝；<br>2. **SSH 选项注入与路径穿越**：`ssh_host` 含 `-oProxyCommand=...`、空格、反引号或 `copy_files` 含 `../`、符号链接、`> 10 MiB`、`> 32` 文件、含明文 API Key 100% 拦截；<br>3. **Setup 失败自动清理**：模拟远端 `setup_command` 返回非 0 或超时，验证整组 SIGTERM/SIGKILL 清理、自动执行 `teardown_command` + `destroy`，账本进入 `destroyed`；<br>4. **Write-Ahead 孤儿回收（泄漏 = 0）**：模拟进程在 `provisioning` / `ready` 态 `SIGKILL` 崩溃，验证启动对账与 `env_reaper` 自动回收并写 `workspace_env_reap_audit`，最终孤儿数 = 0；<br>5. **`looper env doctor` 全 6 项探测**：覆盖全绿、SSH 失败、Broker 禁用、磁盘告警与孤儿检出分支。 |

---

## 9. 量化验收门禁与紧急回滚预案

### 9.1 量化验收门禁

| 轨道 | 验收维度 | 目标阈值 / 硬标准 |
| --- | --- | --- |
| **Track A** | 带活跃步骤 `CONTROL_PLANE` 热升级接管核算准确率（含 `#2277` 16–55ms 竞态与 h3 DB 断连演练） | 连续 20 次演练 `accounted == kept_before` 达成率 **100%**，步骤重复派发数 **= 0** |
| **Track A** | 有活跃长运行步骤时的 `looper service upgrade` 停机空窗与排空等待 | 控制面回合排空 `<= 10s`（无需等待长运行步骤结束），升级后活跃运行中断数 **= 0** |
| **Track A** | 旧记忆双写清理 | `specialist_memories` 与 `manager_scratchpad_entries` 新增自动写入数 **= 0**，`test_bridge_schema_db.py` **100% 通过** |
| **Track B** | 子 Agent Shell / 文件系统 / 沙箱内明文密钥暴露数 | **= 0**（覆盖全部 5 类主流运行时，自动化安全测试 100% 证明） |
| **Track B** | Credential Broker 流式 SSE 代理额外延迟（P99 首字节开销） | **`<= 5ms`**，零响应体全量缓冲 |
| **Track B** | 票据吊销生效延迟 | 运行结束/手动吊销后 **`<= 100ms`** 内拒绝后续请求 |
| **Track C** | `looper env doctor` 全 6 项诊断端到端耗时 | **`<= 15s`**（硬超时上限 `30s`） |
| **Track C** | 远端孤儿实例泄漏数（含 `setup` 失败与控制面 `SIGKILL` 混沌测试） | **= 0**（100% 经自动清理或 `env_reaper` 回收至 `destroyed` 或触发 P1 告警） |
| **Track C** | 跨机执行明文密钥落远端主机次数 | **= 0**（100% 经 SSH 反向隧道回连宿主机 Broker） |

### 9.2 紧急回滚预案

1. **运行期秒级止损开关（零数据丢失）**：
   - **Track C 回退**：将 `remote_execution.enabled` 置为 `false`，所有新任务瞬间回到本机执行；执行 `looper env reap --all` 清理存量远端实例；
   - **Track B 回退**：将 `credential_broker.enabled` 置为 `false`（连带自动阻止新远端任务），所有新启动的本机运行时立即恢复至既有凭据路径；
   - **Track A 回退**：如事务化回执出现极端异常，将 `hot_upgrade.transactional_receipts.enabled` 置为 `false` 并在升级时临时切回 `looper service upgrade --full`（等待步骤排空）。
2. **数据库安全回滚**：
   - 三项迁移（`2920` → `2910` → `2900`）均提供独立无副作用 `rollback_ddl`，且均未修改任何存量表结构，可按逆序干净回滚而不影响 `v2.16.x` 任何既有业务数据。
