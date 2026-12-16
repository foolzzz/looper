# ERD: 自主 EntityWatch 指数退避轮询器与 PR 自动纳管

- **状态**：已定稿，进入实现
- **范围**：`looper/agents/entity_watch_poller.py`、`looper/agents/v1_domains/entity_watch_polling.py`、`looper/agents/v1_domains/task_git_pr.py`、`looper/agents/serve.py`、`looper/agents/mobile_auth.py`、`tests/operation_levels.json`、`tests/test_entity_watch_poller.py`

## 1. 背景与目标

Looper 已经具备耐久化的 `EntityWatch` 状态机（`looper/agents/entity_watch.py` 与 `entity_watches` 表）、统一事件总线（`looper/agents/inbound_bus.py`）以及任务级 PR 创建能力（`tasks.pr_create`）。但在没有外部 GitHub Webhook 隧道（如本机开发环境或私有网络部署）时，已纳管的 PR 缺少自主巡检机制，无法自动感知 CI 失败、评审评论、人工接管提交或 PR 合并/关闭事件。

本方案设计并落地 **EntityWatch 指数退避后台轮询器（`EntityWatchPoller`）** 与 **PR 自动纳管**：

1. **零开销空闲态**：当 `entity_watches` 中无活跃监控记录时，轮询周期直接 no-op，不产生外部 CLI 或网络开销。
2. **有界指数退避**：单条 Watch 从 3 分钟（`180s`）起步，连续无变化时按 2 倍退避至 1 小时封顶（`180 → 360 → 720 → 1440 → 2880 → 3600`），一旦检测到有效变更立即重置回 `180s`。
3. **自动生命周期闭环**：
   - PR 处于 `MERGED` / `CLOSED` 时自动流转至 `WatchState.RESOLVED` 并清除轮询计划；
   - 开启人工提交检测（`metadata.detect_human_commits = true`）且最新提交来自非机器人、非 Agent 作者时自动调用 `record_human_activity` 进入 `HUMAN_TAKEOVER_PAUSED`；
   - 新增失败 CI 检查或新增人类/白名单机器人评论时，通过 `inbound_bus.process_inbound_event` 派发统一 `InboundEvent`（并复用 `entity_watch.is_bot_comment_allowed` 过滤噪声机器人）。
4. **手动与按需触发 API**：通过自动发现的 v1 Domain 提供 `POST /api/v1/digital_employees/watches_poll`（仅限 Operator，移动端只读设备拒绝）。
5. **创建 PR 自动纳管**：`tasks.pr_create` 新增可选参数 `watch: bool = True`，在 PR 创建成功后以 best-effort 方式自动写入一条 `entity_watches` 记录，且写入失败绝不阻断 `pr_create` 主流程。

## 2. 总体架构与核心流程

```text
tasks.pr_create (watch=true)
       │ best-effort upsert_watch(entity_kind="github_pr", entity_ref="owner/repo#num")
       ▼
  entity_watches (PostgreSQL)
       ▲
       │ sweep every 30s (or POST /api/v1/digital_employees/watches_poll)
       ▼
EntityWatchPoller
  ├─ 0 active watches ──▶ no-op
  ├─ next_poll_at > now (unless force=true) ──▶ skip (not_due)
  └─ poll_watch_once()
       ├─ parse_github_pr_ref() (rejects non-PR / malformed refs)
       ├─ _fetch_github_pr_snapshot()  [read-only `gh pr view --json ...`, timeout=15s]
       ├─ Case 1: state in (MERGED, CLOSED) ──▶ transition_watch(RESOLVED) + clear schedule
       ├─ Case 2: headRefOid changed & detect_human_commits & human commit
       │          ──▶ record_human_activity() -> HUMAN_TAKEOVER_PAUSED
       ├─ Case 3: new failing checks / new human or allowlisted-bot reviews & comments
       │          ──▶ reset backoff=180s + inbound_bus.process_inbound_event()
       └─ Case 4: no actionable change
                  ──▶ double backoff interval (cap 3600s) + update next_poll_at
```

## 3. 指数退避状态机

所有时间调度元数据均保存在 `entity_watches.metadata` 中（不新增数据库迁移，保持向后兼容）：

- `poll_interval_seconds`: 当前退避间隔（秒），初始默认 `180.0`，封顶 `3600.0`。
- `next_poll_at`: 下次到期轮询的 UTC ISO-8601 时间戳。
- `last_polled_at`: 最近一次轮询的 UTC ISO-8601 时间戳。
- `last_polled_sig`: 最近一次远端快照的确定性 SHA-256 摘要（覆盖 `state`、`headRefOid`、排序后的失败检查名、评论/评审总数及最新 ID）。
- `seen_failing_checks`: 上一次已上报的失败检查名列表（`headRefOid` 变化时自动清空以便新提交重报）。
- `seen_comment_ids`: 已见过的评论/评审 ID 列表（有界截断至最近 200 条，避免元数据无限膨胀）。
- `last_poll_error`: 最近一次拉取失败的简短错误码（成功轮询后清除）。

退避转换函数 `next_backoff_interval(current_interval, *, changed)` 为纯函数：

| 输入条件 | 计算规则 | 示例序列 |
| --- | --- | --- |
| `changed=True` | 直接返回 `180.0` | 任意值 → `180` |
| `changed=False` | `min(3600.0, max(180.0, current_interval * 2.0))` | `180 → 360 → 720 → 1440 → 2880 → 3600 → 3600` |
| 非法/非有限值输入 | 回退为 `180.0` | `NaN / <=0` → `180` |

当 Watch 进入 `RESOLVED` 或 `HUMAN_TAKEOVER_PAUSED` 时，清除 `poll_interval_seconds` 与 `next_poll_at`，后续后台巡检直接跳过非活跃状态（仅轮询 `watching`、`triaging`、`waiting_gate`、`acting`）。

## 4. 接口与数据结构设计

### 4.1 核心模块 `looper/agents/entity_watch_poller.py`

- **常量**：
  - `INITIAL_INTERVAL_SECONDS = 180.0`
  - `MAX_INTERVAL_SECONDS = 3600.0`
  - `SWEEP_INTERVAL_SECONDS = 30.0`
  - `FETCH_TIMEOUT_SECONDS = 15.0`
- **引用解析**：
  - `parse_github_pr_ref(entity_ref: str) -> tuple[str, int] | None`
  - 支持 `owner/repo#123` 与 `https://github.com/owner/repo/pull/123`（允许末尾 `/`、`?`、`#`）；严格校验 owner/repo 字符集与正整数 PR 号，拒绝路径穿越、空段与非 GitHub URL。
- **只读快照拉取器**：
  - `_fetch_github_pr_snapshot(repo: str, number: int, *, token: str | None = None) -> dict[str, Any] | None`
  - 默认以 `subprocess.run(["gh", "pr", "view", str(number), "--repo", repo, "--json", ...], stdin=DEVNULL, timeout=15.0)` 执行，严格只读且使用白名单环境变量；单测及调用方可注入自定义同步或异步 `fetcher`。
- **单条轮询入口**：
  - `async def poll_watch_once(watch_row, *, fetcher=None, now=None, pool=None) -> dict[str, Any]`
- **后台服务类**：
  - `class EntityWatchPoller`: 提供 `start()`、`async stop()`、`async poll_now(watch_id=None, manager_id=None, force=False, pool=None)`。所有超时控制一律使用 `asyncio.timeout(...)`，禁用 `asyncio.wait_for`。

### 4.2 v1 OpenAPI 接口 `looper/agents/v1_domains/entity_watch_polling.py`

- **端点**：`POST /api/v1/digital_employees/watches_poll`
- **operationId**：`digital_employees.watches_poll`
- **权限与分级**：`operator_only=True`、`risk="write"`、`level=ActionLevel.INSIDE`，并登记在 `tests/operation_levels.json` 与 `looper/agents/mobile_auth.py` 的 `_READ_ONLY_DENIED_OPS` 中。
- **请求 Schema（closed）**：
  - `watch_id`: 可选非空字符串（指定单条 Watch）
  - `manager_id`: 可选字符串（按 Digital Employee 过滤）
  - `force`: 可选布尔值（忽略 `next_poll_at` 立即轮询）
- **响应 Schema（closed）**：
  - `polled`, `changed`, `resolved`, `paused`, `skipped`, `errors`（整型计数）
  - `results`: 单条轮询结果数组（`watch_id`, `entity_ref`, `status`, `changed`, `state`, `dispatched_events`, `next_interval_seconds`, `next_poll_at`, `reason`）

### 4.3 `tasks.pr_create` 自动纳管

- 在 `looper/agents/v1_domains/task_git_pr.py` 的 `tasks.pr_create` 请求 Schema 中新增可选字段 `"watch": {"type": "boolean", "default": True}`。
- 当 `watch` 为真（默认）且 `create_pr` 返回 `ok=True` 与合法 GitHub PR URL 时，解析为 `<owner>/<repo>#<num>` 并 best-effort 调用 `db_autonomy.upsert_watch(manager_id="manager", entity_kind="github_pr", entity_ref=..., metadata={"task_id": task_id, "pr_url": url})`。
- 任意异常均捕获并降级为 debug 日志，不影响 `tasks.pr_create` 的成功返回。

### 4.4 服务生命周期接入 `looper/agents/serve.py`

- 在 `serve.py` 中初始化 `EntityWatchPoller()`，挂载到 `http_server._entity_watch_poller` 供 v1 端点复用；在后台服务启动阶段调用 `entity_watch_poller.start()`，在 `shut_down()` 与 `clean_up_failed_start()` 阶段通过 `stop_component` 安全停止。

## 5. 边界条件与异常兜底

1. **非 PR 或格式错误的 Watch**：`entity_kind` 不在 `{"pull_request", "github_pr"}` 或 `parse_github_pr_ref` 返回 `None` 时直接跳过，不抛异常、不阻断同批次其他 Watch。
2. **`gh` CLI 不可用 / 超时 / 非零退出**：`_fetch_github_pr_snapshot` 返回 `None`；记录 `metadata["last_poll_error"] = "snapshot_unavailable"` 并执行指数退避，防止故障期间每 30 秒高频重试。
3. **非白名单机器人评论噪声**：即便快照摘要因机器人评论变化，只要无新增失败检查、无 `headRefOid` 变化且无人类/白名单机器人评论，则只记录 `seen_comment_ids` 与 `last_polled_sig`，不触发 `InboundEvent`、不重置退避间隔。
4. **重复派发防护**：每条派发事件均携带确定性 `dedupe_key`（基于 `watch_id` + `head_sha`/检查列表 或 `comment_id`），由 `inbound_bus.process_inbound_event` 保证幂等去重；自研机器人身份同样受 anti-self-loop 保护。
5. **优雅关闭**：`stop()` 设置取消事件并取消后台协程，通过 `asyncio.timeout(5.0)` 等待收敛，避免进程退出卡死。

## 6. 验证计划与可观测性

- **结构化日志**：在 `looper.agents.entity_watch_poller` logger 下记录关键状态转换（自动 resolve、人工接管暂停、事件派发计数、拉取失败原因），不输出任何凭据或私有路径。
- **单测覆盖（`tests/test_entity_watch_poller.py`）**：
  1. 指数退避序列 `180 → 360 → 720 → 1440 → 2880 → 3600 → 3600` 及变更重置为 `180`；
  2. `parse_github_pr_ref` 正反例（简写、HTTPS URL、畸形输入拒绝）；
  3. `MERGED` / `CLOSED` 自动流转 `WatchState.RESOLVED` 并停止继续轮询；
  4. `detect_human_commits=True` 检测到人类新提交时自动暂停为 `HUMAN_TAKEOVER_PAUSED`（Agent 作者提交不误暂停）；
  5. 新失败 CI 检查、人类评论、白名单机器人评论触发 `inbound_bus.process_inbound_event`，非白名单机器人评论被过滤忽略；
  6. `digital_employees.watches_poll` OpenAPI Schema 校验、自动发现与移动端只读设备拒绝；
  7. `tasks.pr_create` 的 `watch=True` 默认自动纳管、`watch=False` 关闭纳管以及 DB 异常时的 best-effort 兜底。
- **回归门禁**：运行 `test_entity_watch_poller.py`、`test_api_v1_document.py`、`test_v1_domain_discovery.py`、`test_changelog_fragment_check.py`、`test_tool_levels.py`、`test_digital_employee_autonomy.py`、`test_task_git_pr.py` 与 `test_asyncio_wait_for_ratchet.py`。
