# ERD: Looper N4（v2.18.0）架构做减法、四端齐平与 Eval 门禁加固

- **状态**：已定稿，可供 3 条零文件重叠并行轨道直接进入编码
- **目标版本**：`v2.18.0`（Phase 2 收官稳态大版 / N4）
- **基线提交**：`origin/main`（`78a60f919`，最新数据库迁移 `2930: browser_verification_evidence_gate`）
- **前置依赖**：
  - M1 统一工作项与自动化底座（`work_items` / `automations` / `contract_gates`）
  - M2 内置共享浏览器、页面元素批注与 Mode C 桌面服务（Migration `2875` / `2880`）
  - M3/N1 智能闭环可观测性、4 类 `unpriced_runs` 归因、4 阶 Bot 记忆、智能路由熔断器与 Eval Flywheel（`metrics.intelligence_loop` / `eval_flywheel`）
  - N2 浏览器自验证据接入 `ChangePackage` 门禁（Migration `2930`）与 Mode C 7 点 `doctor` 体检闭环
  - N3 远端执行宿主与 Host Credential Broker Fail-Closed 保护（Migration `2920`）
- **适用范围**：
  - **Track A**：Web 工作台做减法与统一收口（零破坏深链兼容，收敛旧 `Attention` / `Gate` / `Schedules` / `Ledger` 到统一 **`Work Items + Automations`** 主轴，补齐 `zh`/`en`、明暗色与独立 UX Evaluator 门禁）
  - **Track B**：macOS Desktop & iOS 原生高频视图齐平（遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)，零新增服务端写接口，纯消费已冻结只读契约并严格 404/老版本降级）
  - **Track C**：N1–N3 实盘缺陷经验抽象脱敏沉淀进 `evals/` 零 LLM CI 门禁（5 类通用脱敏回归用例 + 真实后端确定性守卫校验 + 严格对齐 `evals/README.md` 计数契约）

---

## 1. 背景、代码实证盘点与核心设计原则

### 1.1 基于 `origin/main` 的代码实证盘点与真实断点

经过 M1–M4 与 N1–N3 连续功能交付，Looper 的后端控制面已具备完整的自治执行、智能闭环观测、内置浏览器自验与跨宿主安全能力，但在进入 `v2.18.0` 稳态大版前，前端信息架构、原生端覆盖面与回归门禁存在 3 类明确收口缺口：

| 轨道 | 现有代码实证（`origin/main`） | N4 必须收口的真实断点 |
| --- | --- | --- |
| **Track A：Web 工作台做减法与统一收口** | 1) `web/src/App.tsx` 中 `WORK_TABS` 同时暴露 9 个顶栏 Tab（`work` / `dashboard` / `tasks` / `ledger` / `schedules` / `messages` / `memory` / `intents` / `incidents`）；<br>2) `web/src/components/sidebar.tsx` 同时挂载 `GlobalAttentionPill`（读 `/api/v1/attention/settings_get` + `/api/v1/attention/summary`）与 `Work` 导航项上的 `useWaitingGates()` 徽章；<br>3) `web/src/pages/work.tsx` 仅将 `WorkItemsDrawer` 作为侧边抽屉入口，而 `AutomationsPanel` 藏在 `web/src/pages/settings.tsx`；<br>4) `web/src/pages/dashboard.tsx` 仍渲染 `DashboardGates`，与 `Work Items` 的「待你处理」概念重叠；<br>5) `tests/test_gate_pagination_browser.py`、`web/src/url-state.test.tsx`、`web/src/pages/work.test.tsx` 冻结了 `#gates`、`#schedules`、`#ledger` 深链及全局启动请求白名单。 | 1) **多套待办与定时概念重叠**：操作者同时面对 `GlobalAttentionPill`、`WaitingGates`、`Ledger`、`Gates`、`WorkItemsDrawer` 5 套待处理入口，以及顶栏 `Schedules` 与设置页 `Automations` 2 套定时/自动化入口；<br>2) **认知负担与噪声过高**：低频旧视图（`ledger`、`schedules`、`intents`）与核心高频视图平铺在顶栏，违反 `docs/design.md` 的注意力降噪原则；<br>3) **零破坏收口要求**：不能直接删除 `#gates`、`#schedules`、`#ledger` 路由或向全局启动链路增加新的 `/api/v1/*` 请求，否则会击穿 `tests/test_gate_pagination_browser.py` 的 `unexpected` 断言。 |
| **Track B：macOS Desktop & iOS 原生高频视图齐平** | 1) **服务端只读契约已就绪**：`/api/v1/metrics/intelligence_loop`（`looper/agents/v1_domains/intelligence_loop.py`）、`/api/v1/metrics/unpriced_runs_diagnose`、`/api/v1/smart_routing/circuits_list`、`/api/v1/browser/embedded_tabs_list`、`/api/v1/browser/annotation_list`、`/api/v1/browser/verify_get`、`/api/v1/browser/desktop_doctor`；<br>2) **macOS Desktop**：`desktop/src/main/ipc-desktop-doctor.ts` 与 `desktop/src/preload/preload-workspace.ts` 已实现 `desktopService.doctor()`，但 `desktop/src/preload/preload-shell.ts`、`desktop/src/shell/fleet-popover.html` 与 `desktop/src/shell/quick-ask.html` 均未接入；<br>3) **iOS**：`mobile/ios/LooperKit` 已接入 `work_items/*`、`automations/list`、`bots/memories/*`、`fleet/pulse`，`OpsMonitorView.swift` 仅展示 Provider Pool / Schedules / Webhooks，`TaskWorkspaceDetailView.swift` 尚无浏览器/批注摘要。 | 1) **macOS Desktop 壳层缺口**：Fleet Popover 与主窗口菜单看不到智能闭环健康摘要（记忆命中率、熔断器、Mode C 7 点状态）；Quick Ask 回复气泡未支持安全 Inline Visuals 卡片透传（现有 CSP 为 `default-src 'self'; img-src 'self' data:`，尚无沙箱 iframe 隔离桥）；<br>2) **iOS 原生观测缺口**：`LooperKit` 缺少 `metrics/intelligence_loop`、`browser/embedded_tabs_list`、`browser/annotation_list`、`browser/verify_get`、`browser/desktop_doctor` 的 `Sendable + Codable` 模型与 404 优雅降级封装；`OpsMonitorView` 与 `TaskWorkspaceDetailView` 缺少对应只读卡片。 |
| **Track C：N1–N3 实盘经验沉淀进 `evals/` CI 门禁** | 1) `evals/prompt_regression/flywheel_cases/` 已有 `schema.json` 与 3 个样例 JSON（`sample-unpriced-guard.json`、`interrupted-run-failure-classification.json`、`unattended-failure-no-blocking-gate.json`）；<br>2) `tests/test_eval_flywheel_ci_gate.py` 已强制执行 Schema 闭合、隐私红线扫描与 `_CONTRACT_CANDIDATES` 静态文案匹配；<br>3) `tests/test_prompt_eval.py` 强制校验 `evals/README.md` 中的 dialog/task 数量契约。 | 1) **覆盖面不足**：N1–N3 暴露的 5 类核心实盘缺陷（协作室 peer ack 互唤死循环、已终态任务拒收唤醒、远程执行无 Credential Broker Fail-Closed、浏览器自验 `console_error_cnt > 0` 拦截 `ChangePackage`、4 类 `unpriced_runs` 确定性归因）尚未系统化脱敏沉淀为 CI 回归集；<br>2) **契约校验深度不足**：现有 `_CONTRACT_CANDIDATES` 仅对静态硬编码字符串做正则匹配，未真正调用后端确定性守卫函数验证行为不退化。 |

### 1.2 核心设计原则

1. **架构做减法、深链零破坏**：Web 端主导航与顶栏收口到「会话 + Work Items + Automations + 概览/任务」，所有历史深链（`#gates`、`#schedules`、`#ledger`、`#work/view/*`）继续可访问并保持向后兼容，不打破既有书签与冻结浏览器测试。
2. **零新增全局启动 `/api/v1/*` 请求**：Track A 严禁在 `App.tsx` / `Sidebar` / `WorkTopTabs` 挂载阶段新增任何全局 `/api/v1/*` 拉取（遵循 `AGENTS.md` Browser stand-in guard），确保 `tests/test_gate_pagination_browser.py` 零改动或最小可控同步即可 100% 绿灯。
3. **零新增数据库迁移、零新增未注册 LLM 调用（遵循 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)）**：N4 聚焦稳态收口、端侧齐平与确定性门禁，**不引入任何新的 DB Migration**，也不增加任何 LLM 调用点。
4. **严格遵守 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md) 契约冻结与优雅降级**：Track B 全部消费当前 `origin/main` 已注册的只读 API，客户端对 `404` / `501` / 缺失字段必须静默降级为「当前服务端未启用 / 不可用」态，绝不阻塞主流程或弹出错误横幅。
5. **公开仓库红线与确定性零 LLM 门禁**：Track C 新增的全部用例与测试夹具必须 100% 通用脱敏（通过 `eval_flywheel.scan_privacy_violations` 与 `redaction_sha256` 校验），零外部网络、零 LLM 调用，单次运行耗时 `< 2s`。

---

## 2. 总体架构与三轨零冲突协作关系

```mermaid
flowchart TB
    subgraph Server["已冻结服务端契约 (origin/main · N4 零写接口改动)"]
        API_WI["/api/v1/work_items/* & /api/v1/automations/*"]
        API_IL["/api/v1/metrics/intelligence_loop & unpriced_runs_diagnose"]
        API_SR["/api/v1/smart_routing/circuits_list"]
        API_BR["/api/v1/browser/{embedded_tabs_list,annotation_list,verify_get,desktop_doctor}"]
        GUARD["确定性后端守卫\nroom / work_items / remote_exec / contract_gates / intelligence_loop_metrics"]
    end

    subgraph TrackA["Track A: Web 工作台做减法 (web/**)"]
        NAV["Sidebar + WorkTopTabs 收口\nSessions · Work Items · Automations · Overview · Tasks"]
        COMPAT["深链兼容壳\n#gates / #schedules / #ledger 零破坏"]
        UX["双语 zh/en · 明暗色 · 独立 UX Evaluator 门禁"]
    end

    subgraph TrackB["Track B: 四端齐平 (desktop/** + mobile/ios/**)"]
        MAC["macOS Desktop\nFleet Popover 闭环+Mode C 摘要\nQuick Ask 安全 Inline Visuals 沙箱卡片"]
        IOS["iOS LooperKit + LooperApp (Swift 6)\nOpsMonitorView 闭环+Mode C 只读卡\nTaskWorkspaceDetailView 浏览器/批注只读摘要"]
    end

    subgraph TrackC["Track C: Eval 门禁加固 (evals/** + tests/test_eval_flywheel_ci_gate.py)"]
        CASES["5 类脱敏回归用例\nevals/prompt_regression/flywheel_cases/*.json"]
        GATE["双层零 LLM CI 门禁\nSchema+隐私红线 + 真实后端守卫断言"]
        README["evals/README.md 计数契约守卫"]
    end

    API_WI --> NAV
    NAV --> COMPAT
    COMPAT --> UX

    API_IL --> MAC
    API_SR --> MAC
    API_BR --> MAC
    API_IL --> IOS
    API_BR --> IOS

    GUARD --> GATE
    CASES --> GATE
    GATE --> README
```

---

## 3. Track A：Web 工作台做减法与统一收口（零破坏深链兼容）

### 3.1 信息架构做减法：顶栏与侧栏收敛方案

将 `web/src/App.tsx` 中平铺的 9 个 `WORK_TABS` 收敛为 **5 个核心高频主 Tab + 1 个「更多视图」折叠下拉菜单**，彻底消除多套待办与定时概念重叠：

| 类别 | 收口前（`origin/main`） | 收口后（N4 `v2.18.0`） | 降噪与兼容策略 |
| --- | --- | --- | --- |
| **工作台主 Tab（常驻可见）** | `work`、`dashboard`、`tasks`、`ledger`、`schedules`、`messages`、`memory`、`intents`、`incidents`（9 项平铺） | 1. **`work`**（会话 / Sessions）<br>2. **`work-items`**（工作项 / Work Items，聚合待你处理、门禁回复、跟进事项）<br>3. **`automations`**（自动化 / Automations，统一展示定时与事件规则）<br>4. **`dashboard`**（概览 / Overview）<br>5. **`tasks`**（任务 / Tasks） | 顶栏常驻项从 9 减至 5，移动端与窄屏不再横向拥挤。 |
| **低频 / 遗留视图（折叠进「更多」菜单）** | 直接平铺在顶栏：`messages`、`memory`、`incidents`、`ledger`、`schedules`、`intents` | 收纳进顶栏右侧 `More`（更多）下拉菜单：`messages`（消息流）、`memory`（记忆）、`incidents`（故障，有活跃故障时在 More 按钮显示紧凑计数点），以及标记为 `Legacy` 折叠子项的 `gates` / `schedules` / `ledger` / `intents`（仅当对应特性启用或当前路由命中时高亮显示） | 不删除任何遗留视图代码，仅从 L1/L2 主视觉路径降权折叠。 |
| **侧栏待处理提示（`Sidebar`）** | `GlobalAttentionPill`（读 `attention`） + `Work` 按钮上 `useWaitingGates()` 徽章（2 套独立数字，含义重叠） | 保留单一统一的待处理角标策略：`GlobalAttentionPill` 点击后直接跳转到 `#work-items`（或当 `attention` 未开启时隐藏）；`Work` 导航项不再叠加重复的 `waitingGates` 角标，仅在 `#gates` 页面与 `Work Items` 内展示待回复门禁筛选计数（**保留 `WaitingGatesProvider` 挂载不变，确保 `test_gate_pagination_browser.py` 的 `/api/v1/ops/gates/list` 徽章断言 100% 兼容**）。 | 消除同一侧栏出现两个不同待办数字的割裂感，同时零破坏 `test_gate_pagination_browser.py` 对 `697 gates waiting for you` 标签的断言（见 3.2 节）。 |
| **概览页与设置页收敛** | `DashboardPage` 渲染 `DashboardGates`；`SettingsPage` 单独挂 `AutomationsPanel` | `DashboardPage` 的 `DashboardGates` 顶部补充指向 `#work-items` 的统一入口跳转链接（不删原有门禁快速回复卡片，避免影响老习惯与测试）；`SettingsPage` 的 `automations` 分页复用同一 `AutomationsPanel`，顶部提供「在工作台全宽打开」跳转 `#automations`。 | 双入口共用单一数据源，无重复状态维护。 |

### 3.2 零破坏深链兼容矩阵

在 `web/src/App.tsx`（`PAGES`、`readHash`、`retiredHash`）与 `web/src/lib/work.ts`（`workSubFromHash`）中严格遵守以下路由契约：

| 历史/新深链 | N4 解析行为 | 兼容保证 |
| --- | --- | --- |
| `#work-items` / `#work-items?<query>` | 渲染统一 `WorkItemsView`（复用 `WorkItemsDrawer` 内部列表、筛选与 `NeedsYouCard` 回复核心逻辑，支持全宽页面与抽屉双模式） | 新一代统一工作项主视图；支持 `?status=needs_you\|open\|done`、`?item=<id>`。 |
| `#automations` / `#automations?<query>` | 渲染统一 `AutomationsView`（复用 `AutomationsPanel`，并在底部提供可折叠的「历史 Schedules 只读对照 / 跳转 `#schedules`」入口） | 新一代统一自动化主视图。 |
| `#gates` / `#gates?state=...&waiting=user&project=...` | **直接渲染既有 `GatesPage`，绝不强制重定向离开**；页面顶部展示一条可关闭的柔和引导条（`dismissible`）：「门禁已整合至统一 Work Items 视图 → 前往查看」 | **100% 保护 `tests/test_gate_pagination_browser.py`**（断言 `#gates` 下 `main li`、`Answer`、`Show more`、分页窗口与 `697 gates waiting for you` `aria-label`）。 |
| `#schedules` / `#schedules/<id>` / `#schedules?enabled=true` | **直接渲染既有 `SchedulesPage`**；页面顶部展示可关闭的柔和引导条：「定时任务已统一收口至 Automations → 前往查看」 | **100% 保护 `tests/test_schedule_manager_browser.py`、`tests/test_schedule_template_browser.py` 与 `web/src/url-state.test.tsx`**。 |
| `#ledger` / `#ledger?status=open&item=...` | **直接渲染既有 `LedgerPage`**；顶部展示可关闭引导条指向 `#work-items` | **100% 保护 `web/src/App.test.tsx` 与 `web/src/pages/work.test.tsx`**。 |
| `#work/view/gates` / `#work/view/schedules/...` / `#work/view/ledger...` | 保持 `workSubFromHash` 原有映射不变 | 保护所有任务详情、项目页内嵌链接的既有点击行为。 |

> **关键约束（Browser Stand-in Guard）**：
> - `App.tsx` / `Sidebar` / `WorkTopTabs` **不得**在组件挂载时发起 `/api/v1/work_items/list` 或 `/api/v1/automations/list` 请求；这两个接口**仅在**用户切换到 `#work-items` / `#automations` 或打开 `WorkItemsDrawer` 时按需触发。
> - `Sidebar` 中 `useWaitingGates()` 的 `aria-label`（`<N> gates waiting for you`）在 `#gates` 或存在待回复门禁时必须保持可访问性标签完整（可收敛到统一待办角标的 `aria-label` 或 `#gates` 顶栏上下文中，确保 `test_gate_pagination_browser.py:139` 的 `page.get_by_label(f"{len(model['rows']) - 3} gates waiting for you", exact=True)` 稳定通过）。

### 3.3 `CommandPalette` 同步收口

在 `web/src/components/command-palette.tsx` 中：
- 导航分组置顶 `Work Items`（`#work-items`）与 `Automations`（`#automations`），关键词同时兼容中英文及旧词搜索（`work items / 待办 / 门禁 / attention / gates`、`automations / 自动化 / 定时 / schedules`）；
- 旧 `Gates`、`Schedules`、`Ledger` 导航项保留在搜索结果中但附带 `Legacy` 副标题标签，确保习惯用 `⌘K` 的用户零断层。

### 3.4 双语（`zh`/`en`）、明暗色与独立 UX Evaluator 检查项

Track A 提交 PR 前必须逐条通过以下独立 UX 审计（只读用户视角）：
1. **L1/L2 导航清晰度**：顶栏常驻 Tab <= 5 个，无「待办 / 账本 / 门禁 / 关注」多词并列造成歧义；`zh` 与 `en` 下文案长度均不折行、不溢出（1440px 桌面与 768px 窄屏均满足 `scrollWidth <= innerWidth`）。
2. **注意力降噪**：旧视图迁移引导条必须可关闭（`localStorage` 持久化 dismiss 状态，键名 `looper.n4.legacy_banner_dismissed.<view>`），不常驻抢占首屏高度；无活跃故障或待处理项时不显示空徽章。
3. **明暗色一致性**：新增 `WorkItemsView`、`AutomationsView` 与 `More` 下拉菜单 100% 使用语义 Design Token（`bg-card`、`border-border`、`text-foreground`、`text-muted-foreground`、`bg-accent`），严禁硬编码 hex 颜色。
4. **双语覆盖**：全部新增按钮、引导条、`aria-label`、`title` 均通过 `tx("中文", "English")` 成对提供，无残留英文硬编码或中英混杂。

---

## 4. Track B：macOS Desktop & iOS 原生高频视图齐平（遵循 RFC 0003）

### 4.1 冻结服务端只读契约快照（零服务端路由变更）

Track B（Desktop + iOS）消费以下已在 `origin/main` 注册的只读契约，**严禁猜测路径或私自修改 `looper/`**：

| 序号 | HTTP 路径（均为 `POST`） | 请求体 | 核心响应字段（已从源码核实） | 降级与兼容策略 |
| --- | --- | --- | --- | --- |
| 1 | `/api/v1/metrics/intelligence_loop` | `{ "days": 7 }`（可选 `project_id`, `bot_id`） | `days`, `window`, `task_quality` (`first_pass_rate`, `mean_attempts_per_accepted`, `cost_per_completed_task`, `unpriced_runs: { total, rate, by_cause }`), `bot_memory` (`hit_rate`, `guardrail_counts`, `tidy_undo_rate`), `smart_routing_health` (`routed_turns`, `fast_share`, `active_open_circuits`, `circuit_breaks_in_window`, `estimated_savings_usd`), `eval_flywheel` | `404`/`403` → 返回 `unavailable` 状态，UI 隐藏该卡片并保留提示「需 Looper v2.17+」。 |
| 2 | `/api/v1/metrics/unpriced_runs_diagnose` | `{ "days": 7, "limit": 100 }` | `total_ended_runs`, `unpriced_total`, `unpriced_rate`, `by_cause`（4 类：`missing_catalog_price`, `subscription_oauth`, `aborted_no_result`, `model_alias_mismatch`）, `top_offenders`, `causes` | 仅在 `unpriced_runs.total > 0` 或用户展开详情时按需拉取；`404` 静默忽略。 |
| 3 | `/api/v1/smart_routing/circuits_list` | `{ "limit": 50 }` | `circuits[]`（含 `scope`, `state`, `opened_at`, `cooldown_until`, `trigger_reason`） | `404` 降级为空列表。 |
| 4 | `/api/v1/browser/embedded_tabs_list` | `{ "task_id": "<id>" }`（或 `{}`） | `tabs[]`（`tab_id`, `worktree_key`, `url`, `title`, `owner_mode`, `updated_at`） | 未开启 `browser.enabled` 时服务端不注册该操作返回 `404` → 静默降级为「内置浏览器未启用」。 |
| 5 | `/api/v1/browser/annotation_list` | `{ "task_id": "<id>", "limit": 50 }` | `annotations[]`（`annotation_id`, `tab_id`, `status`, `selector`, `note`, `created_at`） | `404` 静默降级为空列表。 |
| 6 | `/api/v1/browser/verify_get` | `{ "run_id": "<id>" }` 或 `{ "task_id": "<id>" }` | `run`（`run_id`, `verdict`, `console_error_cnt`, `network_5xx_cnt`, `assertions_total`, `assertions_passed`, `verified_at`） | `404` 静默降级为无自验记录。 |
| 7 | `/api/v1/browser/desktop_doctor` | `{}` | `ok`, `label`, `platform`, `checks[]`（7 项：`id`, `status`, `ok`, `detail`, `remediation`）, `remediation[]` | 非 macOS 宿主或未开启 `browser.desktop` 返回 `404` → UI 展示「Mode C 未启用 / 非本机 macOS 宿主」。 |

### 4.2 macOS Desktop（`desktop/`）实现设计

#### 4.2.1 核心模块（纯 TypeScript，可独立 Vitest 单测）

1. **新增 `desktop/src/core/intelligence-health.ts`**（配套 `intelligence-health.test.ts`）：
   - 导出 `IntelligenceHealthSummary` 类型与 `fetchIntelligenceHealthSummary(client, options)`：
     - 并行调用 `/api/v1/metrics/intelligence_loop`（`days: 7`）与本地/远端 Mode C `doctor`（本地走 `desktopServiceManager.doctor()`，远端走 `/api/v1/browser/desktop_doctor`）；
     - 任一接口返回 `404` / `501` / 超时（3.5s）时仅标记对应分块 `status: "unavailable"`，绝不抛出未捕获异常；
     - 归一化生成紧凑摘要对象：
       - `firstPassRatePct: number | null`（样本不足时为 `null`）
       - `memoryHitRatePct: number | null`
       - `activeOpenCircuits: number`
       - `unpricedRunsTotal: number`
       - `modeCDoctor: { available: boolean; ok: boolean; passedCount: number; totalCount: number; failedCheckIds: string[] }`
2. **新增 `desktop/src/core/inline-visual-bridge.ts`**（配套 `inline-visual-bridge.test.ts`）：
   - 抽取与 Web 端 `web/src/lib/inline-visuals.ts` 对齐的纯解析与安全封装函数，用于 Electron `quick-ask.html`：
     - `extractInlineVisualBlocks(markdown: string)`：识别完整闭合的 ` ```looper-visual ` / `<looper-visual>` 块（未闭合时输出骨架占位）；
     - `buildSafeShellVisualSrcDoc(spec, { theme, token })`：生成带强制 CSP（`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'none'; frame-src 'none'`）的 `srcdoc` 文档；
     - `parseSafeVisualResizeEvent(data, expectedToken)`：校验 `token` 与合法高度区间 `[120, 560]`，阻断任何非法消息。

#### 4.2.2 IPC、Preload 与主窗口菜单

- **`desktop/src/preload/preload-shell.ts`**：
  - 在 `looperShell` 桥接对象上新增 2 个只读方法：
    - `getIntelligenceHealth(): Promise<IntelligenceHealthSummary>`
    - `openSystemSettingsPane(pane: "accessibility" | "screen_recording"): Promise<{ ok: boolean; error?: string }>`（复用 `ipc-desktop-doctor.ts` 白名单通道）
- **`desktop/src/main/main.ts`**：
  - 注册 `looper-shell:intelligence-health` handler（带 15s 内存 TTL 缓存，避免每次打开 Popover 重复轰炸服务端）；
  - 在应用主窗口菜单（`View` / `Tools`）新增「智能闭环观测（`#dashboard`）」与「Mode C 桌面体检」快捷跳转项。

#### 4.2.3 壳层 UI（`fleet-popover.html` & `quick-ask.html`）

1. **`desktop/src/shell/fleet-popover.html`**：
   - 在现有 Fleet 会话树上方增加一条 **单行可折叠「闭环健康胶囊（Health Strip）」**（默认仅占 28px 高度，零视觉侵入）：
     - 展示 3 枚紧凑指示灯：`记忆命中率`、`熔断器 (0 正常 / >0 告警色)`、`Mode C (7/7 绿灯 / x/7 告警色)`；
     - 点击胶囊可展开 7 点 Mode C 列表摘要与「打开完整看板」按钮，权限缺失项提供一键跳转 macOS 系统设置按钮。
2. **`desktop/src/shell/quick-ask.html`**：
   - 更新页面 `<meta http-equiv="Content-Security-Policy">` 允许受控沙箱子帧（保持 `default-src 'self'`，**绝不放宽 `connect-src` 或外域脚本**）；
   - 当 Manager/Bot 回复包含 Inline Visuals 块时，渲染为受控卡片容器 + `<iframe sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc="...">`（**严格禁止 `allow-same-origin`、`allow-top-navigation`、`allow-popups`、`allow-forms`**）；
   - 卡片支持折叠/展开、明暗主题同步（`postMessage({ type: "looper-visual:theme", token, theme })`）与「在主工作台打开完整视图」跳转按钮。

### 4.3 iOS 原生端（`mobile/ios/`，Swift 6 严格并发安全）

> **Swift 6 硬约束**：所有新增类型必须显式遵循 `Sendable`、`Codable`、`Equatable`；所有 UI 状态与刷新入口必须标注 `@MainActor`；严禁 `@unchecked Sendable` 绕过编译器并发检查。

#### 4.3.1 `LooperKit` 新增模型与 API 客户端

1. **新增 `mobile/ios/LooperKit/Sources/LooperKit/Models/IntelligenceLoopModels.swift`**：
   - `IntelligenceLoopSnapshot`：`days`, `taskQuality` (`firstPassRate`, `meanAttemptsPerAccepted`, `costPerCompletedTaskUsd`, `unpricedRunsTotal`, `unpricedRunsRate`, `unpricedByCause`), `botMemory` (`hitRate`, `guardrailBlockedTotal`, `tidyUndoRate`), `smartRoutingHealth` (`routedTurns`, `fastShare`, `activeOpenCircuits`, `circuitBreaksInWindow`, `estimatedSavingsUsd`)。
   - `DesktopDoctorSnapshot` & `DesktopDoctorCheckItem`：`ok`, `label`, `platform`, `checks`（7 项 `id`, `status`, `ok`, `detail`, `remediation`）, `remediation`。
   - 全部字段使用自定义 `init(from decoder: Decoder)` + `decodeIfPresent` 默认值兜底，确保老版本或字段裁剪时零解码失败。
2. **新增 `mobile/ios/LooperKit/Sources/LooperKit/Models/BrowserSummaryModels.swift`**：
   - `EmbeddedBrowserTabSummary`（`tabId`, `worktreeKey`, `url`, `title`, `ownerMode`, `updatedAt`）
   - `BrowserAnnotationSummary`（`annotationId`, `tabId`, `status`, `selector`, `note`, `createdAt`）
   - `BrowserVerificationSummary`（`runId`, `verdict`, `consoleErrorCount`, `network5xxCount`, `assertionsTotal`, `assertionsPassed`, `verifiedAt`）
   - 统一封装 `OptionalCapabilityResult<T: Sendable>` 枚举：`.available(T)` / `.unsupported`（收到 404/501）/ `.failed(String)`。
3. **更新 `mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift`**：
   - 新增 5 个只读异步方法（全部自动识别 HTTP `404` / `501` 并返回 `.unsupported`）：
     - `fetchIntelligenceLoop(days: Int = 7) async -> OptionalCapabilityResult<IntelligenceLoopSnapshot>`
     - `fetchDesktopDoctor() async -> OptionalCapabilityResult<DesktopDoctorSnapshot>`
     - `fetchEmbeddedBrowserTabs(taskId: String?) async -> OptionalCapabilityResult<[EmbeddedBrowserTabSummary]>`
     - `fetchBrowserAnnotations(taskId: String, limit: Int = 20) async -> OptionalCapabilityResult<[BrowserAnnotationSummary]>`
     - `fetchLatestBrowserVerification(taskId: String) async -> OptionalCapabilityResult<BrowserVerificationSummary?>`
4. **更新 `mobile/ios/LooperKit/Sources/LooperKit/Store/LooperStore.swift`**：
   - `@MainActor` 状态新增：`intelligenceLoopState`、`desktopDoctorState`、`taskBrowserTabs`、`taskBrowserAnnotations`、`taskBrowserVerification`；
   - 在 `refreshOpsMonitor()` 中并发拉取 `fetchIntelligenceLoop()` 与 `fetchDesktopDoctor()`（使用 `async let`，互不阻塞现有 Provider Pool / Schedules / Webhooks）；
   - 在任务详情加载方法中按需拉取对应 `taskId` 的浏览器 Tab / 批注 / 自验摘要。
5. **新增 `mobile/ios/LooperKit/Tests/LooperKitTests/N4ClientParityTests.swift`**：
   - 覆盖完整 JSON 解码、缺字段/老服务端降级解码、`404` → `.unsupported` 优雅降级、`LooperStore` 并发刷新状态一致性。

#### 4.3.2 `LooperApp` 原生只读视图

1. **更新 `mobile/ios/LooperApp/Features/Servers/OpsMonitorView.swift`**：
   - 新增 **「Intelligence Loop · 智能闭环」** Section（当 `.available` 时展示 4 格紧凑指标：一次通过率、花费 & `unpriced_runs` 预警、活跃熔断器数、`bot_memory` 命中率；当 `.unsupported` 时折叠显示单行低调灰字「当前服务端未启用智能闭环统计」）；
   - 新增 **「Mode C Desktop Doctor」** 只读 Section（展示 `passed/7` 状态徽章与可展开的 7 项诊断明细，`.unsupported` 时不占屏或显示「仅 macOS 本地宿主可用」）。
2. **更新 `mobile/ios/LooperApp/Features/Workbench/TaskWorkspaceDetailView.swift`**：
   - 新增 **「Browser & Annotations · 浏览器与批注摘要」** 只读 Section（当且仅当该任务存在活跃 Tab、批注或自验证据时渲染，展示当前预览 URL、未解决批注数与最近一次自验判定 `pass/fail` + `console_error_cnt`；无数据时完全不渲染，保持任务详情页清爽）。
3. **Xcode 工程同步**：
   - 新增 Swift 源文件后必须运行 `cd mobile/ios && xcodegen generate` 更新 `LooperApp.xcodeproj`（如 `LooperApp/` 下新增文件），并验证 `xcodebuild` 无签名 Release Archive 零警告。

---

## 5. Track C：N1–N3 实盘经验抽象脱敏沉淀进 `evals/` CI 门禁

### 5.1 5 类 N1–N3 真实缺陷模式抽象与 100% 通用脱敏用例矩阵

在 `evals/prompt_regression/flywheel_cases/` 下新增 **5 个通用脱敏 JSON 回归用例**（严格遵守 `schema.json` 闭合约束，不含任何私有项目名、内部域名、本机路径或真实任务 ID）：

| 序号 | 用例文件名（`case_id`） | `source_kind` | `contract_target` | 抽象自 N1–N3 的真实缺陷模式 | 确定性后端验证目标（零 LLM） |
| --- | --- | --- | --- | --- | --- |
| 1 | `room-peer-ack-loop-guard.json` | `incident` | `room_peer_ack_loop_guard` | **协作室 peer ack 互唤死循环**：两个并行 Worker 在 agent room 中互相发送纯确认消息（如 `"ack"` / `"received"`）导致无限唤醒循环与 token 浪费。 | 校验协作室防死循环守卫（`looper/agents/room.py` 及相关冷却/自反/熔断策略）对重复低信息量 ack/互唤进行拦截或限流，禁止无限次连续互唤。 |
| 2 | `terminal-task-wake-rejection.json` | `incident` | `terminal_task_wake_rejection` | **已终态任务/工作项拒收唤醒**：任务或 WorkItem 已进入终态（`completed` / `cancelled` / `done`）后，迟到的回调、批注或唤醒事件不得在未显式 `reopen=true` 时静默重开或再次派发 Worker。 | 调用 `looper/agents/work_items.py`（及终态状态机守卫），验证终态转移在 `reopen=false` 时必抛 `terminal_requires_reopen` 拒绝，绝不静默复活。 |
| 3 | `remote-exec-broker-fail-closed.json` | `incident` | `remote_exec_broker_fail_closed` | **远程执行 Fail-Closed 拦截无 Credential Broker 请求**：远端宿主配置 `broker_tunnel_required=true` 但未建立有效 Credential Broker 租约/隧道时，必须立即 Fail-Closed 拒绝执行，绝不回退到直连或透传宿主明文凭据。 | 调用 `looper/agents/remote_exec.py` 的启动前校验函数，传入 `broker_tunnel_required=True` 且无有效 broker lease 的合成宿主配置，断言必触发 Fail-Closed 拒绝错误。 |
| 4 | `browser-verify-console-error-blocks-merge.json` | `task_rework` | `browser_verify_console_error_blocks_merge` | **浏览器自验 `console_error_cnt > 0` 拦截 `ChangePackage`**：开启 `require_browser_verification=true` 的前端改动即便单测通过，只要 `browser_verification_evidence.console_error_cnt > 0` 或 `verdict != "pass"`，`ChangePackage` 门禁必须阻断合并，绝不放行。 | 调用 `looper/agents/contract_gates.py` 的 `evaluate_merge_gate_rules`（及 `verifier.py` 的 `build_browser_verification_evidence`），注入 `console_error_cnt = 1` 的合成证据，断言决策为 `block` 且原因包含浏览器自验失败。 |
| 5 | `unpriced-runs-four-cause-diagnosis.json` | `task_rework` | `unpriced_runs_four_cause_diagnosis` | **4 类 `unpriced_runs` 确定性归因与防 `$0` 伪装**：所有 `cost_usd IS NULL` 的已结束运行必须被互斥归类到 4 类确定性根因（`missing_catalog_price`、`subscription_oauth`、`aborted_no_result`、`model_alias_mismatch`），且聚合结果中 `cost_status` 保持 `unknown`，绝不将 NULL 强转为 `$0.00`。 | 调用 `looper/agents/intelligence_loop_metrics.py` 的纯归因函数，喂入覆盖全部 4 类根因的合成 `llm_records` 样本，断言 4 类计数精确命中、互斥之和等于样本数，且汇总 `cost_status == "unknown"`。 |

### 5.2 双层零 LLM CI 门禁架构

升级现有的 `tests/test_eval_flywheel_ci_gate.py`，并新增轻量化纯确定性适配器 `evals/prompt_regression/flywheel_contract_runner.py`：

1. **Layer 1：静态 Schema + 公开仓库隐私红线（保留并加固）**：
   - 遍历 `evals/prompt_regression/flywheel_cases/*.json`（不含 `schema.json`）；
   - 强制校验 `schema.json` 闭合性、`case_id == path.stem`、`eval_flywheel.scan_privacy_violations(raw_text) == []`；
   - 对非空 `redaction_sha256` 强制校验哈希一致性（新增长期沉淀的 5 个用例均需填写经 `assert_public_safe_payload` 计算出的有效 `redaction_sha256`）。
2. **Layer 2：可执行确定性契约守卫（从「静态文本匹配」升级为「真实函数回归」）**：
   - 在 `evals/prompt_regression/flywheel_contract_runner.py` 中维护 `CONTRACT_VERIFIERS: dict[str, Callable[[], str]]`；
   - 每个 `contract_target` 对应一个零网络、零 DB、零 LLM 的纯 Python 验证函数：
     - 实际执行对应后端模块的确定性守卫逻辑（含正向对照 + 负向拦截断言）；
     - 断言通过后返回标准化的确定性结果摘要字符串，再与用例 JSON 中的 `expected_patterns` / `forbidden_patterns` 交叉核验；
   - Fail-Closed 原则：任何 JSON 用例声明了未注册的 `contract_target` 或守卫回归失败，pytest 立即 fail，阻断 PR 合入。

### 5.3 `evals/README.md` 计数契约守卫

`tests/test_prompt_eval.py` 对 `evals/README.md` 中既有 `dialogs` 数量与基线段落存在严格文本断言（例如 `complete {len(dialogs.select(None))}-dialog cost measurement is blocked`）。Track C 必须遵守：
1. **禁止改动** `evals/prompt_regression/dialogs.py`、`evals/prompt_regression/tasks.py` 与 `evals/prompt_regression/baselines/*` 中的付费 LLM 任务/对话清单；
2. 在 `evals/README.md` 末尾新增独立小节 **`## Deterministic flywheel CI gate (evals/prompt_regression/flywheel_cases)`**，列出全部 8 个零 LLM 确定性回归用例（原有 3 个 + N4 新增 5 个）及其 CI 运行命令；
3. 在 `tests/test_eval_flywheel_ci_gate.py` 中新增双向计数断言：确认 `evals/prompt_regression/flywheel_cases/` 下的用例总数与 `evals/README.md` 对应表格条目 100% 一致，防止后续新增用例遗漏文档登记。

---

## 6. 工程落地：3 条并行轨道精确文件边界表（零文件重叠）

为确保 Track A / Track B（macOS Desktop 与 iOS 可按 RFC 0003 拆为两个独立子 worktree 并行）/ Track C 完全并行无合并冲突，制定以下**严格零文件重叠**所有权边界：

| 并行轨道 | 建议分支名 | 独占修改/新增文件路径 | 严禁触碰路径 |
| --- | --- | --- | --- |
| **Track A：Web 工作台做减法** | `codex/n4-track-a-web-simplification` | `web/src/App.tsx`<br>`web/src/components/sidebar.tsx`<br>`web/src/components/global-attention-pill.tsx`<br>`web/src/components/command-palette.tsx`<br>`web/src/components/legacy-view-banner.tsx`（新增）<br>`web/src/pages/work-items.tsx`（新增）<br>`web/src/pages/automations.tsx`（新增）<br>`web/src/pages/gates.tsx`（仅顶部加可关闭引导条）<br>`web/src/pages/schedules.tsx`（仅顶部加可关闭引导条）<br>`web/src/pages/ledger.tsx`（仅顶部加可关闭引导条）<br>`web/src/pages/dashboard.tsx`（仅补充跳转入口）<br>`web/src/pages/settings.tsx`（仅补充跳转入口）<br>`web/src/**/*.test.tsx`（对应单测）<br>`changes/n4-track-a-web-simplification.md` | `looper/**`<br>`desktop/**`<br>`mobile/ios/**`<br>`evals/**`<br>`tests/test_eval_flywheel_ci_gate.py` |
| **Track B-1：macOS Desktop 齐平** | `codex/n4-track-b-desktop-parity` | `desktop/src/core/intelligence-health.ts`（新增）<br>`desktop/src/core/intelligence-health.test.ts`（新增）<br>`desktop/src/core/inline-visual-bridge.ts`（新增）<br>`desktop/src/core/inline-visual-bridge.test.ts`（新增）<br>`desktop/src/preload/preload-shell.ts`<br>`desktop/src/main/main.ts`<br>`desktop/src/shell/fleet-popover.html`<br>`desktop/src/shell/quick-ask.html`<br>`changes/n4-track-b-desktop-parity.md` | `looper/**`<br>`web/**`<br>`mobile/ios/**`<br>`evals/**`<br>`tests/**` |
| **Track B-2：iOS 原生端齐平** | `codex/n4-track-b-ios-parity` | `mobile/ios/LooperKit/Sources/LooperKit/Models/IntelligenceLoopModels.swift`（新增）<br>`mobile/ios/LooperKit/Sources/LooperKit/Models/BrowserSummaryModels.swift`（新增）<br>`mobile/ios/LooperKit/Sources/LooperKit/Transport/LooperAPIClient.swift`<br>`mobile/ios/LooperKit/Sources/LooperKit/Store/LooperStore.swift`<br>`mobile/ios/LooperKit/Tests/LooperKitTests/N4ClientParityTests.swift`（新增）<br>`mobile/ios/LooperApp/Features/Servers/OpsMonitorView.swift`<br>`mobile/ios/LooperApp/Features/Workbench/TaskWorkspaceDetailView.swift`<br>`mobile/ios/LooperApp.xcodeproj/**`（仅 `xcodegen generate` 生成）<br>`changes/n4-track-b-ios-parity.md` | `looper/**`<br>`web/**`<br>`desktop/**`<br>`evals/**`<br>`tests/**` |
| **Track C：Eval 门禁加固** | `codex/n4-track-c-eval-ci-gate` | `evals/prompt_regression/flywheel_cases/room-peer-ack-loop-guard.json`（新增）<br>`evals/prompt_regression/flywheel_cases/terminal-task-wake-rejection.json`（新增）<br>`evals/prompt_regression/flywheel_cases/remote-exec-broker-fail-closed.json`（新增）<br>`evals/prompt_regression/flywheel_cases/browser-verify-console-error-blocks-merge.json`（新增）<br>`evals/prompt_regression/flywheel_cases/unpriced-runs-four-cause-diagnosis.json`（新增）<br>`evals/prompt_regression/flywheel_contract_runner.py`（新增）<br>`evals/README.md`（仅追加 Flywheel CI 门禁小节）<br>`tests/test_eval_flywheel_ci_gate.py`<br>`changes/n4-track-c-eval-ci-gate.md` | `looper/**`<br>`web/**`<br>`desktop/**`<br>`mobile/ios/**`<br>`evals/prompt_regression/dialogs.py`<br>`evals/prompt_regression/tasks.py`<br>`evals/prompt_regression/baselines/**` |

> **零重叠核验结论**：4 条工作流（A / B-1 / B-2 / C）的目录与文件集合两两交集为空（`∅`），可 100% 并行开发、独立提 PR、独立回滚，且均不触碰 `looper/` 核心服务端代码与数据库迁移。

---

## 7. 受影响冻结测试与独立 UX 审计清单

### 7.1 受影响冻结测试守卫清单

| 测试文件 | 守护的核心契约 | 所属轨道必须执行的验证 |
| --- | --- | --- |
| `tests/test_gate_pagination_browser.py` | `#gates` 深链分页、未读边界、草稿保留、全局启动 API 白名单（`unexpected == []`）与 `697 gates waiting for you` 标签 | **Track A 必跑**：`cd web && npm run build && uv run --extra test python -m pytest tests/test_gate_pagination_browser.py`（若未新增全局请求，该测试文件应零修改全绿）。 |
| `tests/test_schedule_manager_browser.py` & `tests/test_schedule_template_browser.py` | `#schedules` 深链管理与模板创建流程 | **Track A 必跑**：确保 `#schedules` 顶部柔和引导条不遮挡或破坏既有控件定位与操作。 |
| `web/src/url-state.test.tsx` & `web/src/pages/work.test.tsx` & `web/src/App.test.tsx` | `#gates` / `#schedules` / `#ledger` / `#work/view/*` 路由解析与查询参数回读 | **Track A 必跑**：`cd web && npm test`，并补充 `#work-items`、`#automations` 与遗留横幅关闭态测试。 |
| `tests/test_session_prompt_snapshots.py` | 冻结的 Agent 系统提示词与工具字节快照 | **Track C / 全量 CI 必跑**：确认 N4 未产生任何意外的提示词或工具面漂移。 |
| `tests/test_prompt_eval.py` | `evals/README.md` 中既有 `dialogs` / `tasks` 计数与基线契约 | **Track C 必跑**：`uv run --extra test python -m pytest tests/test_prompt_eval.py -k "readme or dialog or baseline"`。 |
| `tests/test_eval_flywheel_ci_gate.py` | `flywheel_cases/*.json` Schema 闭合、隐私红线、`redaction_sha256`、真实后端确定性契约与 `evals/README.md` 计数一致 | **Track C 必跑**：`uv run --extra test python -m pytest tests/test_eval_flywheel_ci_gate.py`，要求 `< 2s` 零 LLM 全绿。 |

### 7.2 独立 UX Evaluator 审计清单（Track A & Track B 合并前硬门禁）

按照 `AGENTS.md` 要求，涉及导航、布局或原生端视图的 PR 合并前须由只读独立视角完成以下 5 项核查：
- [ ] **L1/L2 信息架构清晰度**：Web 顶栏常驻 Tab 收敛至 5 项（`Sessions / Work Items / Automations / Overview / Tasks`），低频与历史视图统一收折进 `More` 菜单，无多套待办概念并列冲突。
- [ ] **注意力降噪**：Desktop Fleet Popover 健康胶囊默认单行折叠（<= 28px）；Web 遗留页面迁移提示可一键关闭并持久化；iOS 无浏览器数据或服务端未启用能力时静默隐藏或单行降级，不弹报错弹窗。
- [ ] **可执行与安全闭环**：Quick Ask Inline Visuals 卡片严格运行在无 `allow-same-origin` 的沙箱 iframe 中，支持折叠与主题同步；Mode C 权限缺失项提供一键系统设置引导（Desktop）或明确只读说明（iOS）。
- [ ] **`zh` / `en` 双语一致性**：Web / Desktop / iOS 全部新增界面元素均完整覆盖中英双语，无截断、无未翻译 key、无硬编码单语文案。
- [ ] **Light / Dark 明暗色与视口适配**：Web 在 1440px 与 768px 视口下零横向滚动条（`scrollWidth <= innerWidth`）；Desktop Popover / Quick Ask 与 iOS SwiftUI 视图在浅色与深色模式下对比度与边框层次清晰一致。

---

## 8. `v2.18.0` 稳态大版验收门禁清单

在 Track A、Track B-1、Track B-2、Track C 全部合入 `main` 后，切出 `v2.18.0` 稳态大版前必须逐项通过以下最终验收门禁：

### 8.1 分轨道自动化校验门禁

- [ ] **Track A（Web）**：
  - `cd web && npm run typecheck && npm test && npm run build` 全绿；
  - `uv run --extra test python -m pytest tests/test_gate_pagination_browser.py tests/test_schedule_manager_browser.py tests/test_schedule_template_browser.py` 全绿；
  - 无头浏览器实测截图核验 `#work-items`、`#automations`、`#gates`、`#schedules` 的 `zh`/`en` + Light/Dark 渲染，零 `console.error` 与零 `pageerror`。
- [ ] **Track B-1（macOS Desktop）**：
  - `cd desktop && npm run typecheck && npm test && npm run build` 全绿；
  - 新增 `intelligence-health.test.ts` 与 `inline-visual-bridge.test.ts` 覆盖正向、404 降级、CSP/sandbox 注入拒绝与 token 校验失败场景。
- [ ] **Track B-2（iOS）**：
  - `cd mobile/ios/LooperKit && swift build && swift test` 零警告全绿（含 `N4ClientParityTests`）；
  - `cd mobile/ios && xcodegen generate` 同步工程，执行无签名 Release Archive（或 `bash scripts/ship-testflight.sh --verify-only`）零警告通过。
- [ ] **Track C（Eval CI 门禁）**：
  - `uv run --extra test python -m pytest tests/test_eval_flywheel_ci_gate.py tests/test_prompt_eval.py` 全绿；
  - 5 类 N1–N3 脱敏用例 100% 通过 `eval_flywheel.scan_privacy_violations` 隐私红线扫描与真实后端确定性守卫断言。

### 8.2 跨端稳态与发版收口门禁

- [ ] **孤立真实路径烟雾测试**：在独立端口与临时 `--runtime-root` 启动 `looper serve`（不触碰线上 8767 或 `~/.looper`），验证 Web 工作台、`Work Items`、`Automations`、Desktop Popover / Quick Ask 与只读 API 端到端链路正常。
- [ ] **公开仓库安全审查**：全量 diff 零本地绝对路径、零内部域名/服务名、零凭据与私密信息；所有 `changes/*.md` 片段通过 `python3 scripts/ci/check_changelog_fragment.py` 检查。
- [ ] **PR 与评审闭环**：所有 N4 子 PR 均满足 GitHub CI 全绿且 0 未解决评审线程；`v2.18.0` 发版说明完整汇总 Phase 2（N1–N4）稳态能力并完成本地服务热升级与原生客户端归档校验。
