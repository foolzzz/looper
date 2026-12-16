# 账号额度高水位（>97%）新会话派发拦截与常驻会话粘性方案

## 1. 背景与目标

在多账号池（`provider_pool`）及单账号 OAuth 场景下，线上观察到四类关联缺陷：

1. **高水位仍继续派发新会话**：`account_pool._window_vetoes_group` 仅在 `utilization >= 1.0`（100%）时拒绝选号，且对任何观测超过 20 分钟（`FRESH_WINDOW_MAX_AGE`）的窗口直接忽略——即使其 `resets_at` 仍在数天后未重置。结果已达 97%–99% 周额度的账号仍不断承接新会话并撞上 429。
2. **全池不可用时静默回退宿主机登录态**：`agent_settings._check_profile_settings` 在 `has_pooled_accounts(provider.id)` 为真但 `select_account_for_launch` 返回 `None` 时未设置 `profile_error`，导致请求静默落回宿主机全局凭据继续派发。
3. **常驻会话每轮 LRU 翻转导致会话丢失**：`db_pool.list_accounts` 按 `last_used_at ASC` 排序，`Manager` / `Planner` / `TaskManager` 未对已建立会话保留账号粘性，多账号场景下每轮切换账号目录，触发常驻运行时 `session/load` 失败并被迫重建会话、重复消耗完整上下文额度。
4. **旧版 provider 窗口镜像按 `active[0]` 抖动**：`pool_quota._mirror_primary_windows` 仅同步排序首位的账号窗口，随 LRU 翻转在 98% 与 15% 间反复覆盖 `provider_limit_windows`，引发后台准入车道频繁误暂停/恢复告警。

**目标**：
- 任何账号只要匹配配额组的未重置窗口使用率 **超过 97%**（`utilization > 0.97`），**一律禁止派发新会话或故障转移新会话**；
- 已有其他可用账号（`<= 97%`）时自动按同优先级低使用率优先路由，全池均超 97% 或冷却时显式拒绝新会话启动，绝不静默泄露到宿主机登录态；
- 已建立的常驻会话保留粘性账号亲和，在原账号未硬耗尽（`< 100%` 且未冷却）前可完成当前会话，避免中途丢上下文；一旦原账号硬耗尽需切换新账号建新会话，新目标账号仍严格受 `<= 97%` 门禁保护；
- `provider_limit_windows` 镜像取同 provider 活跃且未冷却账号中的最低使用率，消除多账号池误触发后台车道抖动。

## 2. 核心设计

### 2.1 常量与窗口有效性

- `NEW_SESSION_MAX_UTILIZATION = 0.97`
- `MAX_WINDOW_CYCLE_AGE = timedelta(days=8)`
- `_window_is_active_for_group(row, account_id, quota_group, now)`：
  - 若 `resets_at` 非空：仅当 `resets_at > now` 且观测距今不超过 `MAX_WINDOW_CYCLE_AGE` 时有效（窗口到期即自动失效，未到期前不因超过 20 分钟而丢失高水位状态）；
  - 若 `resets_at` 为空：沿用 `(now - observed_at) <= FRESH_WINDOW_MAX_AGE`。

### 2.2 选号优先级与新旧会话区分

`select_account_for_launch(..., new_session: bool = True, sticky_account_id: str | None = None)`：

1. 候选分层顺序：`session_pin`（显式会话固定）→ `sticky_session`（已建常驻会话粘性）→ `profile_binding` → `pool`；
2. `pool` 层内按 `(priority, round(max_active_utilization, 4), last_used_at, created_at, account_id)` 排序：同优先级优先选剩余额度更充足的账号，使用率相等时保持原有 LRU 顺序；
3. 对每个候选账号计算 `candidate_new_session = True if new_session else (account_id != sticky_account_id)`：
   - `candidate_new_session == True`：只要 `status == "rejected"` 或 `max_utilization >= 1.0`（`quota_exhausted`）或 `max_utilization > 0.97`（`high_utilization`），直接拒绝；
   - `candidate_new_session == False`（仅限已有常驻会话继续使用原 `sticky_account_id`）：允许在 `< 1.0` 且未冷却时继续当前会话；若原账号硬耗尽触发切号，因切到新账号必然新建 CLI 会话，其余候选均按 `candidate_new_session = True` 严格受 `<= 97%` 约束。

### 2.3 全池高水位拒发与单账号兜底

- `agent_settings._check_profile_settings` 新增 `new_session: bool = True, sticky_account_id: str | None = None`，且 `select_account_for_launch` 传入 `touch=wait`（只读视图查询不污染 LRU 时间戳）。
- 账号池存在但 `select_account_for_launch` 返回 `None` 时，调用 `account_pool.pool_exhausted_problem(...)` 写入 `profile_error`，拒绝派发新会话，绝不回退宿主机登录态。
- 非账号池 OAuth Provider 在 `new_session=True` 时调用 `account_pool.unpooled_new_session_problem(...)`：若未重置窗口使用率 `> 0.97`（且不干扰 `admission.enabled()` 下针对 `rejected / >= 1.0` 的既有冻结探活队列），显式返回 `profile_error` 拒绝派发新会话。

### 2.4 常驻会话粘性接线

- `ManagerSession` 增加内存态 `sticky_pool_account_id: str | None = None`（`session_id` 清空或重置时自动清零），`Manager._load_agent_settings` 按 `bool(session.session_id)` 传递 `new_session` 与 `sticky_account_id`。
- `Planner._load_agent_settings` 按 `bool(plan.session_id)` 传递 `new_session` 与上一轮 `pool_account.account_id`。
- `TaskManager` 增加 `self._sticky_pool_account_id`（`session_id` 清空时重置），通过 `load_task_manager_settings(..., new_session=..., sticky_account_id=...)` 透传。

### 2.5 池维度窗口镜像防抖

`pool_quota._mirror_primary_windows` 汇总同一 `provider_id` 下所有活跃且未冷却账号的同名窗口，将最低使用率（最健康可用余量）同步到 `provider_limit_windows`，确保只要池中仍有健康账号，后台准入车道不会因另一高水位账号反复暂停/恢复。

## 3. 验收与监控

- 覆盖 `0.97` 边界放行、`0.9701`/`0.98` 拒发、45 分钟前观测的未重置周窗口持续拦截、全池超 97% 返回 `profile_error` 不漏回宿主机、已有会话粘性保活与故障转移新账号仍受 97% 约束、非池单账号超 97% 拒发、以及 `_mirror_primary_windows` 池最低水位镜像等全部单元测试。
- 线上验证：`loopercli --json overview` 零不健康项，高水位账号不再被派发新会话且不再触发后台车道每分钟暂停/恢复抖动。
