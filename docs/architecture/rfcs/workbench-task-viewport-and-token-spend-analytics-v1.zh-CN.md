# ERD: Workbench 任务对话区空间优化与按项目 / 任务 / 时间段汇总的 Token 预算花费统计

- **状态**: 实施中
- **范围**: `looper/db/llm_records.py`, `looper/agents/v1_domains/costs.py`, `web/src/pages/work.tsx`, `web/src/components/work-now.tsx`, `web/src/components/task-gates.tsx`, `web/src/components/token-spend-analytics.tsx`, `web/src/lib/api-costs-analytics.ts`, `web/src/pages/dashboard.tsx`, `web/src/pages/project.tsx`, `web/src/pages/settings.tsx`

## 1. 背景与目标

### 1.1 工作台任务对话区垂直空间被严重挤压
在工作台（`Work`）选中正在运行或已处理多个审批门禁（User Gates）的任务时，固定在对话消息列表上方的非滚动头部堆叠了过多内容：
1. 任务标题栏 + 独立占一行的项目名 + 视图切换 Tabs 行；
2. 多个步骤执行者会话标签（`规划者会话`、`步骤 1`、`步骤 3` ...）自动换行成多行；
3. `现在`（`WorkNow`）面板即使在所有门禁均已关闭（`passed` / `cancelled`）、不需要用户任何操作的情况下，仍然展开显示 `需要你做什么` 标题、全部历史已通过门禁列表，且默认自动展开最后一条已关闭门禁的完整决定与计划变更，导致真正的对话滚动区高度被压缩至不足 100px。

**目标**：
- 合并项目名与 `打开任务页面` 为同一行，并将步骤智能体会话标签改为单行可横向滚动条；
- 当任务当前没有待处理的门禁（`waiting === false`）时，`WorkNow` 默认将已关闭历史门禁折叠为单行计数胶囊（如 `已处理 3 个关卡`），点击后再按需展开，且工作台内的已关闭门禁默认收起（同时保持组件挂载以确保门禁关闭瞬间未发出的草稿不丢失）；
- 为 `[data-work-now]` 增加最大高度上限（`max-h-[36dvh] overflow-y-auto`），确保即使存在活跃等待门禁时，对话区与输入框也始终拥有充足的阅读和输入空间。

### 1.2 Token 与预算花费统计缺少多维下钻与时间段筛选
现有能力仅提供：
- 概览页的静态「今日花费」卡片（仅显示今日按量计费/订阅折算两项数字与花费守卫余量）；
- 单任务抽屉内的全周期单任务费用明细；
- Agent MCP 工具 `/api/v1/ops/costs`（仅返回美元金额，不含 Token 明细且未在前端提供多维可视化看板）。

**目标**：
- 提供统一的只读分析接口 `POST /api/v1/costs/analytics`（`cost_analytics`，自动生成 `loopercli cost-analytics` CLI 命令），支持：
  - **时间段筛选**：预设 `today`（今日）、`24h`（近 24 小时）、`7d`（近 7 天）、`30d`（近 30 天）、`this_month`（本月）、`all`（全部时间），以及自定义起止日期 `since` / `until`；
  - **汇总口径一致**：同时统计按量计费支出（`provider_priced_usd`）、订阅折算花费（`equivalent_usd`）、合计折算（`total_usd`）与完整 Token 构成（`input_tokens`、`cache_read_tokens`、`cache_creation_tokens`、`output_tokens`、`total_tokens`、缓存命中率分子/分母），并提供 `unassigned`（前台管家及未归属项目运行）桶，保证 `sum(projects) + unassigned == total`；
  - **项目维度（Project Rollup）**：按项目聚合任务数、运行次数、Token 构成、花费与项目单任务预算上限，并支持一键下钻筛选该项目的任务明细；
  - **任务粒度（Task Breakdown）**：按任务展示状态、所属项目、运行次数、窗口内 Token 与花费、以及任务预算进度（`all_time_spent_usd` vs `COALESCE(t.budget_usd, p.task_budget_usd)`），支持搜索、排序（按花费 / 按 Token / 按运行次数 / 按最近活跃）与分页，点击任务直接留在工作台内打开；
- 在三个入口无缝复用同一套组件：工作台「概览」Tab、「项目详情 -> Token 与花费」Tab、以及「设置中心 -> 花费控制」。

## 2. 接口与数据结构设计

### 2.1 `POST /api/v1/costs/analytics` (`cost_analytics`, `ActionLevel.INSIDE`)

**请求参数（JSON Body）**：
- `period`: `"today" | "24h" | "7d" | "30d" | "this_month" | "all"`（可选，与 `since`/`until` 互斥；默认 `"7d"`）
- `since`: `string | null`（`YYYY-MM-DD` 或 ISO-8601 时间戳，含起）
- `until`: `string | null`（`YYYY-MM-DD` 计整天，或 ISO-8601 时间戳，不含止；校验 `until > since`）
- `project_id`: `string | null`（可选，按项目 ID 过滤）
- `project`: `string | null`（可选，按项目名过滤，与 `project_id` 互斥）
- `search`: `string | null`（可选，按任务标题 / ID / 项目名模糊匹配）
- `sort_by`: `"cost" | "tokens" | "runs" | "recent"`（默认 `"cost"`）
- `limit`: `integer`（`1..200`，默认 `50`）
- `offset`: `integer`（`>= 0`，默认 `0`）

**响应结构（`result`）**：
```json
{
  "since": "2026-12-10T00:00:00+00:00",
  "until": null,
  "project_id": null,
  "project_name": null,
  "total": {
    "runs": 120,
    "running": 2,
    "unpriced_runs": 1,
    "cost_status": "unknown",
    "provider_priced_usd": 1.25,
    "equivalent_usd": 18.4,
    "total_usd": 19.65,
    "input_tokens": 420000,
    "output_tokens": 95000,
    "cache_read_tokens": 3100000,
    "cache_creation_tokens": 180000,
    "total_tokens": 3795000,
    "cache_reported_runs": 118,
    "cache_hit_prompt_tokens": 3680000,
    "cache_hit_read_tokens": 3100000
  },
  "unassigned": { "...same metrics..." },
  "projects": [
    {
      "project_id": "proj-...",
      "project_name": "mr-review",
      "project_task_budget_usd": 5.0,
      "tasks_count": 6,
      "...same metrics..."
    }
  ],
  "tasks": [
    {
      "task_id": "task-...",
      "name": "MR !26 review",
      "status": "executing",
      "project_id": "proj-...",
      "project_name": "mr-review",
      "last_run_at": "2026-12-17T06:28:00+00:00",
      "task_budget_usd": 5.0,
      "own_budget_usd": null,
      "all_time_spent_usd": 2.15,
      "...same metrics..."
    }
  ],
  "total_tasks": 14,
  "more_tasks": 0
}
```

### 2.2 兼容性与边界约束
- 原有 `POST /api/v1/ops/costs` 与 `RESULTS["costs"]` 契约完全保持不变。
- `llm_records` 中 `input_tokens` / `output_tokens` / `cache_read_tokens` / `cache_creation_tokens` 可能为 `NULL`，聚合时使用 `COALESCE(sum(...), 0)::bigint`；缓存命中率仅在完整上报了 `input_tokens`、`cache_read_tokens`、`cache_creation_tokens` 的运行集合上计算，避免分母偏小导致虚高。
- 所有时间过滤均作用于 `r.created_at >= $since AND r.created_at < $until`，单次查询显式使用 `LIMIT`/`OFFSET` 控制任务明细返回规模。

## 3. 验收标准
1. 后端单测覆盖周期解析、自定义时间段校验、项目汇总 + 未归属桶对账、任务 Token 与预算进度计算、搜索/排序/分页及 `loopercli cost-analytics`。
2. 前端单测覆盖 `WorkNow` 已关闭门禁默认折叠与展开、`TokenSpendAnalytics` 时间段切换、项目下钻任务与中英文展示。
3. Headless 浏览器实测截图（中/英、浅/深色）并通过独立 UX 评估审计，确认工作台任务对话区可视高度大幅恢复、Token 预算统计在概览/项目/设置三处均清晰可用。
