# Wave 19 ERD：前台秘书响应速度优化与 `loopercli playbook` 管理命令

- **状态**：实施中（Tier L2）
- **目标版本**：Wave 19
- **关联文档**：
  - [agent-system.md](../agent-system.md)
  - [wave18-secretary-domain-leader-delegation-v0.zh-CN.md](wave18-secretary-domain-leader-delegation-v0.zh-CN.md)
  - [RFC 0001：模型用途可配置](../../../rfc/0001-model-uses-are-configurable.md)

## 1. 背景与目标

### 1.1 前台秘书响应慢的根因拆解

针对本机真实会话延迟统计（Dashboard 面板首字与回复 P50/P95 及即时通讯私聊回包耗时），端到端耗时由四段组成：

1. **同步 MCP 探活阻塞（`ManagerOps.tools_problem()`，冷启动及每次空闲超过 5 分钟约 1.2s–2.5s）**：
   每次超过 `PROBE_KEPT_SECONDS`（300s）后，用户发消息时会在关键路径上同步 `subprocess.run` 拉起 `looper mcp-server` 完成 `initialize` + `tools/list`，导致日常间歇性对话几乎每次都要支付冷探活耗时。
2. **ACP 预热池未接入真实生产入口（冷会话启动 3.5s–6.5s）**：
   `WarmAcpPool` 与 `AcpResidentSession.prime_warm_standby()` 虽已存在，但 `looper/` 中没有调用方在服务启动、新建命名会话（`manager_sessions.create`）或重置会话（`manager_sessions.reset`）时触发预热；且每个命名会话拥有独立的 `_session_root()` 路径，必须按精确会话目录和 `spec_fingerprint` 预热才能在首次发消息时命中。
3. **上下文装配串行查库（`ManagerAgent._sections()`，约 60ms–250ms）**：
   项目列表、模板、工作流、就绪任务、未决门禁与（启用协作时）领域主管列表按顺序串行 `await`，本可一次并发完成。
4. **前台模型配置选择（运营调优项，非硬编码）**：
   按 RFC 0001 严禁硬编码模型 ID；前台 `manager` 角色可在运行期独立配置为低延迟 Profile，同时保持 `system` / `planner` / `advisor` 使用高推理强度 Profile。

### 1.2 Playbook CLI 管理缺口

Playbook 后端接口（`digital_employees.playbooks_{list,upsert,delete,match}`）已完备，但 `loopercli` 缺少面向日常维护与脚本自动化的顶层 `playbook` 子命令，导致修改 SOP 需要手拼 JSON 或打开浏览器逐个编辑。

## 2. 方案设计

### 2.1 `loopercli playbook`（含 `playbooks` 别名）

在 `looper/loopercli.py` 的 `HAND_COMMANDS` 中注册 `playbook` 及同义别名 `playbooks`，覆盖以下子命令：

| 子命令 | 后端操作 | 说明 |
| --- | --- | --- |
| `list [--manager ID] [--enabled-only]` | `POST /api/v1/digital_employees/playbooks_list` | 表格展示全部或指定员工的 Playbook（支持 `--json`） |
| `get SLUG_OR_ID [--manager ID]` | `playbooks_list` | 按 `playbook_id` 或规范化 `slug` 精确读取完整内容（含 `sop_markdown`）；多员工同名且未传 `--manager` 时显式报错 |
| `put SLUG [--manager ID] --title TITLE ...` | `playbooks_upsert` | 全量创建/覆盖，支持 `--sop` / `--sop-file PATH|-`、`--keywords`、`--tools`、`--stakes`、`--enabled/--no-enabled` |
| `update SLUG_OR_ID [--manager ID] ...` | `playbooks_list` + `playbooks_upsert` | 局部读取合并写入，只覆盖显式传入的字段，未传字段原样保留；至少需提供一个变更参数 |
| `delete SLUG_OR_ID [--manager ID]` | `playbooks_list`（按需解析）+ `playbooks_delete` | 支持按 `slug` 或 `playbook_id` 删除 |
| `match QUERY [--manager ID] [--max-playbooks N] [--max-chars N]` | `playbooks_match` | 本地快速验证某句输入会命中哪些 Playbook 及注入的 Markdown |

**凭据与权限边界**：
- 本地操作员直接执行 `loopercli playbook ...`（未显式传 `--client-file` 且未设置 `LOOPER_CLIENT_FILE`）时，自动复用 `~/.looper/operator-token`（即使本机已存在 `~/.looper/client.json`）。
- 当调用方显式指定 `--client-file` 或 `LOOPER_CLIENT_FILE` 且未提供 `--operator-token-file` / `LOOPER_OPERATOR_TOKEN_FILE` 时，拒绝静默提权并提示需要 operator token（严格保持 `tests/test_loopercli_ops.py` 安全不变量）。

### 2.2 前台秘书响应速度三层优化

1. **`ManagerOps.tools_problem()` Stale-While-Revalidate + 启动预热（`looper/agents/ops/service.py`）**：
   - 新增 `STALE_PROBE_MAX_SECONDS = 3600`、`prewarm_probe()` 与 `close_probe()`。
   - `ManagerFleet.load()` 在非测试环境下对已加载的 `ManagerOps` 异步发起 `prewarm_probe()`，并在 `ManagerFleet.stop()` 优雅取消。
   - `tools_problem(allow_stale=None)`：
     - 若上一次探活曾失败（`_last_probe_problem is not None`），强制同步探活，绝不掩盖真实故障。
     - 若 `_working_at` 在 `PROBE_KEPT_SECONDS`（300s）内，直接返回 `None`（0ms）。
     - 若 `_working_at` 在 `[300s, 3600s)` 且启用 SWR（生产默认开启，`PYTEST_CURRENT_TEST` 下默认关闭以保持单测确定性），立即触发后台去重刷新 `prewarm_probe()` 并直接返回 `None`（0ms）。
     - 冷启动首次尚未完成预热时，复用进行中的 `_probe_task`（避免重复起子进程）。
2. **`ManagerAgent._sections()` 并发查库（`looper/agents/tiers/manager.py`）**：
   - 在 `CLIENT_ALLOWLIST`、`ScopeAudience.OPERATOR` 以及默认全量分支中，将互相独立的 DB section 查询改为 `asyncio.gather(...)` 并发执行，返回行顺序与此前逐字节一致。
   - 不改动 `PREPARATION_STEPS` 顺序与 `DEFAULT_SYSTEM_PROMPT`，不引入任何新的 `/api/v1/*` `operationId`。
3. **打通 `WarmAcpPool` 启动、新建会话（`+`）与重置会话预热**：
   - `AcpResidentSession._ensure()` 采纳预热句柄后触发非阻塞后台补池（按 LRU 上限 `max_total=2` 严格控容）。
   - `ManagerAgent` 新增 `prime_session_warm_standby(key)` 与 `schedule_prime_session(key)`：在对应 `SessionKey` 上下文内组装与首轮完全一致的只读 `Launch`、`prompt_file`、`command` 与 `env`，使用临时只解析不启动的 `resident_session` 调用 `prime_warm_standby()` 写入 `WarmAcpPool`，**不修改 `self._claude.started`**，确保 `_render_state` 与停止矩阵行为不变。
   - `ManagerFleet.load()` 启动时为默认员工的 `MAIN_SESSION` 调度预热；`manager_sessions.create` 与 `manager_sessions.reset` 在创建/重置命名会话后立即调度对应 `operator:<thread_id>` 的预热，使用户在工作台点 `+` 打字期间即可完成 ACP 与 MCP 握手。

## 3. 边界、异常兜底与可观测性

- 所有后台预热仅作性能优化：捕获非取消异常并记录 debug 日志，绝不阻断服务启动、会话创建或正常回退冷启动。
- `PYTEST_CURRENT_TEST` 环境下后台预热与默认 SWR 关闭，防止单测产生游离后台任务；单测可通过显式参数或 `LOOPER_ACP_WARM_POOL=1` 精确覆盖全部路径。
- 通过 `manager_metrics/get` 的 `ack` 与 `first_reply` 延迟指标及 `AcpResidentSession` 的 `warm_standby=True` 阶段事件观测预热命中率与耗时收益。

## 4. 验收标准

1. `tests/test_loopercli_playbook.py` 覆盖 `list/get/put/update/delete/match`、`playbooks` 别名、`--sop-file -`、本地 operator-token 自动发现及显式 `--client-file` 禁止静默提权。
2. `tests/test_secretary_speed.py` 覆盖 `tools_problem` SWR 0ms 返回 + 后台刷新 + 故障同步重检 + 并发去重、`_sections()` 并发执行耗时与顺序一致性，以及 `prime_session_warm_standby` 精确命中 `WarmAcpPool`（`warm_adopted is True`）。
3. 既有契约与门禁测试全绿：`test_loopercli_ops.py`、`test_warm_acp_pool.py`、`test_manager_stop_faults.py`、`test_intents_default_off.py`、`test_task_drafts_db.py`、`test_async_file_io_ratchet.py`。
