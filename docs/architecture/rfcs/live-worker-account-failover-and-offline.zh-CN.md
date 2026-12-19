# ERD: Live Worker 账号不可用自动熔断、切换与下线机制

## 1. 背景与问题

当某个 Provider 账号池中的凭证缺失或失效（例如 `AccountPoolError: pooled credential file is missing`、HTTP `401 Unauthorized`）或命中限流（`429`）时，传统 `WorkerPool` 已实现两级故障转移（同池切换健康账号 → Profile Fallback），但 `LiveWorkerPool`（Employee 模式）尚未接入：

1. **坏账号持续保持 `active`**：`LiveWorkerPool` 未调用 `account_pool.handle_account_failure_and_next`，坏账号不会被标记为 `signed_out` 或进入冷却，后续所有新任务会反复命中同一坏账号并秒败。
2. **同池存在健康账号也不切换**：即使同 Provider 池内存在其他健康账号（或 Profile 配置了 `fallback_profile_id`），Live Worker 仍直接失败，不会自动切换重跑。
3. **无可用备用时未自动下线与引导替换**：当所有账号与 Fallback 均不可用时，故障席位仍以 `failed` 停留在任务栏中，也未明确告知协调员不要重试该失效 Profile、应改派其他健康 Profile 或降级推进。

## 2. 方案设计（三级容错闭环）

1. **故障分类（`_classify_live_auth_failure`）**：
   - 识别 `AccountPoolError` / `credential file is missing` / `401 Unauthorized` / `Missing bearer` / `authentication required` / `not logged in` → `FailureCause.LOGIN`；
   - 识别 `429` / `rate limit` / `rateLimitExceeded` / `quota exceeded` → `FailureCause.RATE_LIMIT`。
2. **Tier 1：同 Provider 账号池熔断 + 自动切换**：
   - 在 `_LiveHandle` 记录 `session_spec` 与 `launch_settings`（含 `pool_account`）；
   - 命中 `LOGIN` / `RATE_LIMIT` 时调用 `account_pool.handle_account_failure_and_next(...)`（上限 `MAX_POOL_HOPS`），立刻将失效账号标为 `signed_out`（或限流冷却）；
   - 若同池存在健康备用账号，关闭旧会话并基于 `replace(settings, pool_account=next_acct)` 重建会话，记录 `phase` 活动事件后自动重试本轮。
3. **Tier 2：Profile Fallback 链切换**：
   - 同池无健康账号时，若当前 Profile 配置了 `fallback_profile_id`，通过 `agent_settings.fallback_settings(...)`（遵循 `cross_runtime_fallback` 策略）切换至可用备用 Profile，更新 DB `profile_id`/`runtime_type`，记录 `phase` 活动事件后自动重试。
4. **Tier 3：彻底无可用账号时自动下线并唤醒协调员替换/降级**：
   - 将该席位状态置为 `released`（自动下线，同时保留 `last_outcome="failed"` 与完整错误摘要），写入 `error` 活动事件（`Worker @<seat> taken offline (auth/account unavailable): ...`）；
   - 以 `reason="worker_auth_offline"` 立即唤醒协调员，明确告知失效 Profile 与原因，指示不要重试该 Profile，改派其他健康 Profile 或基于剩余健康席位继续推进。
   - 在 `LIVE_WORKERS_CONTRACT` 补充对应编排准则。

## 3. 验收标准

- 同池存在健康账号时，`AccountPoolError` / `401` 自动将坏账号标为 `signed_out` 并切至健康账号重试成功，不中断任务；
- 同池无健康账号但有 `fallback_profile_id` 时自动切至备用 Profile 重试成功；
- 同池与 Fallback 均不可用时，坏账号被标为 `signed_out`、席位自动下线为 `released`（`last_outcome="failed"`）、写入红色错误活动，并立即以 `worker_auth_offline` 唤醒协调员指导替换或降级。
