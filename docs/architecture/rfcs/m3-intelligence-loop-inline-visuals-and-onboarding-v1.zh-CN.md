# ERD: Looper M3（v2.16.2）智能闭环实盘调优 + 对话即配置与内嵌动态可视化

- **状态**：已定稿，可供 3 条零文件重叠并行轨道直接进入编码
- **目标版本**：`v2.16.2`（M3）
- **基线提交**：`origin/main`（`a5e11bf3c`，当前最新已落盘迁移 `2875: embedded_browser_control`，M2 Track C 预留 `2880: browser_tab_annotations`，M3 从 `2890` 起安全编排）
- **适用范围**：
  - **Track A**（Migration `2890`）：4 层 Bot 记忆 & Tidy-up 实盘观测看板（`/api/v1/metrics/intelligence_loop` + `unpriced_runs > 0` 四类根因定位入口）+ 失败/多次重试样本一键脱敏转 `evals/` 回归用例飞轮与确定性 CI 门禁
  - **Track B**（严格遵循 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)）：`smart_routing` 灰度降本引擎（灰度百分比 + 按项目 opt-in + 阶段/难度分流）与防「省小钱亏大钱」自动回退熔断器（`routing_circuit_breaks` + Eval 负样本线索回流）
  - **Track C**（Web + Desktop + iOS [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)）：AI-Native 原生交互表达——对话流内嵌安全 CSP 沙箱动态可视化（Inline Visuals，复用并升级 W14-A Artifacts 沙箱）+ 低摩擦「对话即配置」首轮 Onboarding（跳过大表单、首轮真实任务后自动沉淀 `SOUL.md` 草案人工确认、缺连接器/渠道授权内联交互卡片）

---

## 1. 背景、代码实证盘点与核心设计原则

### 1.1 现状实证盘点（基于 `origin/main` 源码核查）

| 能力域 | 现有代码实证 | M3 待补齐的核心缺口 |
| --- | --- | --- |
| **任务质量与成本观测** | `looper/agents/metrics.py`、`looper/db/metrics.py`、`looper/db/task_outcomes.py`、`looper/db/llm_records.py` 与 `/api/v1/metrics/{task_outcomes,step_attempts,task_collaboration,collaboration_overview}` 已实现任务一次通过率（`step_first_pass_rate`）、平均尝试次数（`step_attempts_per_accepted`）、按计费口径拆分的单任务花费（`provider_priced` / `equivalent`）及 `CostStatus`（`known` / `estimated` / `subscription_unpriced` / `unknown`）。 | 1) 缺少聚合「任务质量 + 成本健康 + Bot 记忆命中 + 护栏统计 + Tidy-up 撤销率 + 路由熔断」的统一智能闭环观测端点；<br>2) `llm_records` 仅汇总 `unpriced_runs` 计数（`COUNT(*) FILTER (WHERE status <> 'running' AND cost_usd IS NULL)`），当看板出现 `unpriced_runs > 0` 时，操作者无法一键分辨是「模型目录缺四字段定价」「OAuth 订阅未映射」「异常中断/超时无终态 result」还是「网关返回别名未归一化」，缺乏逐因归类与修复入口。 |
| **Bot 4 层记忆与 Tidy-up** | `looper/db/migrations/bot_operational_memory.py`（`2830`）、`looper/agents/bot_memory.py`、`looper/agents/bot_memory_guardrails.py`、`looper/agents/bot_memory_tidy.py`、`looper/agents/v1_domains/bot_memories.py` 与 `web/src/components/bot-memory-panel.tsx` 已完整落地 4 层记忆（`SOUL.md` / `MEMORY.md` / `memory/<topic>.md` / `memory/archive.md`）、6 道确定性宿主护栏、凌晨 3 点无工具 `L<n>#<sha4>` JSON Tidy-up 与一键 Undo。 | 1) `bot_memory.py` 注入 Prompt 时未记录读命中遥测，无法统计各层命中率与字符预算利用率；<br>2) `bot_memory_history.guardrail_events` 仅记录原始 JSONB，缺少跨 Bot / 时间窗的 6 道护栏拦截分布与操作者回退/覆写导致的「误杀率」指标；<br>3) 缺少凌晨 3 点 Tidy-up 的提炼产出（`merge`/`retire`/`demote`/`journal_migrate`/`operator_chat_add`）与撤销率聚合。 |
| **失败转 Eval 飞轮** | `looper/agents/eval_flywheel.py` 与 `/api/v1/eval_flywheel/{capture,list,run_smoke}` 已支持手工输入失败摘录，经 `redact`/`redact_diagnostic`/`_LOCAL_ABS_PATH_RE` 脱敏写入 `<runtime_root>/.local/eval_flywheel/<case_id>.json` 并执行零 LLM 确定性正则/子串冒烟；`evals/prompt_regression/` 承载仓库级回归套件。 | 1) 尚未打通「从真实失败/多次重试任务（`tasks` + `step_attempts`）或路由熔断负样本一键自动抽取、脱敏并导出为 `evals/prompt_regression/flywheel_cases/` 回归用例」的闭环；<br>2) 缺少针对导出回归用例的零 LLM 确定性 CI 门禁（Schema 合法性 + 零隐私泄露红线 + 契约断言回归）。 |
| **`smart_routing` 难度分级路由** | `looper/agents/smart_routing.py` 与 `/api/v1/smart_routing/{get,update,preview}` 已落地 `SmartRoutingConfig`（存 `system_settings["routing.smart_tiers"]`，默认 `enabled=false`）、确定性 `classify_turn_complexity()` 与 `resolve_routed_profile()`。 | 1) **实证断线**：`smart_routing.py` 目前仅被 `smart_routing.preview` 调用，尚未接入真实执行链路（Worker / Explorer / Live Worker / Manager）；<br>2) 缺少灰度百分比（`rollout_percent`）、按项目 opt-in（`project_opt_in`）与按阶段锁定策略（读代码/跑命令/样板分流至快速 Profile，拆解/诊断/终审强制锁定强模型 Profile）；<br>3) 缺少基于真实重试率与单任务总花费的自动回退熔断器（防低价模型引发返工导致总成本反升）。 |
| **Artifacts 沙箱与对话流可视化** | `web/src/lib/artifacts.ts` 已实现 `ARTIFACT_IFRAME_CSP`（`default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none';`）、`sanitizeArtifactHtml()` 与 `buildSandboxedSrcDoc()`；`web/src/components/work-artifacts-canvas.tsx` 已实现右侧分屏画布与 `data-theme` 监听。 | 1) 富图表/对比卡/成本复盘只能折叠在右侧 Artifacts 侧栏，对话流正文（`web/src/components/markdown.tsx` / `work-conversation.tsx`）无法原生内嵌自适应高度的交互式可视化卡片；<br>2) 沙箱尚未注入完整宿主明暗语义 CSS Token（`--lv-*`）与安全高度自适应协议（`postMessage` nonce 校验 + 高度钳制）；<br>3) 缺少统一的结构化指令/事件契约（`::looper-visual{...}` / ```` ```looper-visual ````）。 |
| **Bot 创建与首轮 Onboarding** | `web/src/pages/digital-employee-hub.tsx` 与 `web/src/components/managers-settings.tsx` 的新建 Bot 入口直接弹出完整 `ManagerForm`（名称、描述、提示词、路由模式、别名、工具、任务范围、模板等）；`looper/agents/employee_soul_assembly.py` 与 `DigitalEmployeeSoulView` 已支持 `SOUL.md` 8 层组装预览。 | 1) 新建 Bot 首轮门槛高，需手填大表单才能开始第一轮对话；<br>2) 首轮真实任务完成后缺少自动增量沉淀 `SOUL.md` 草案并在对话流内弹出人工一键确认卡的闭环；<br>3) 当对话中缺少渠道绑定、项目挂载或技能/MCP 授权时，只能报错或让用户切去设置页配置，缺少对话流内联交互式 Connect / Setup 卡片。 |

### 1.2 核心设计原则

1. **量化先于调优（Observe Before Optimize）**：任何记忆策略与低价路由放量都以真实实盘指标为依据——无样本或 `cost_status == "unknown"` 时绝不把 `NULL` 当作 `$0` 误判为「降本成功」。
2. **严格遵守 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)**：
   - 路由档位、回退目标与 `SOUL.md` 草案提炼 **100% 通过已配置 `AgentProfile` 与 `REGISTRY` 注册用点解析**，严禁任何硬编码模型名、供应商或绕过 `Launch` / `model_call` 的直连调用；
   - 所有降级分流与熔断回切均经 `looper/agents/fallback_policy.py` 显式可见、类型化落盘，并受 `model_uses.cross_runtime_fallback` 约束；
   - `SOUL.md` 草案提炼复用既有注册用点 `memory_draft`（`Requirement.NO_TOOLS`, `NOT_GATEWAY_TRANSLATED`），不新增未注册 LLM 调用点。
3. **默认关闭基线守卫（Default-Off Guard）**：所有影响默认执行路径、Prompt、启动请求或 UI 布局的 M3 能力全部由 `system_settings` 开关门控且默认关闭，确保既有冻结快照与 `tests/test_gate_pagination_browser.py` 零回归。
4. **安全与隔离红线**：
   - Inline Visuals 复用 `ARTIFACT_IFRAME_CSP`，`<iframe sandbox="allow-scripts" srcDoc={...} />` 严禁 `allow-same-origin`、严禁任何外网请求（`connect-src 'none'`）；
   - Eval 飞轮导出用例在落盘前必须经过多阶段脱敏与隐私静态门禁，严禁泄露本地绝对路径、凭证、Token 或内部链接。
5. **严格三轨零文件重叠并行**：Track A / Track B / Track C 的后端、前端与测试文件边界完全互斥；Migration `2890` 由 Track A 独占定义且表间零跨轨外键耦合，支持三轨并行开发与独立验收。

---

## 2. 总体架构与三轨协作关系

```mermaid
flowchart TB
    subgraph TrackA["Track A: 智能闭环实盘观测 + Eval 飞轮 (Migration 2890)"]
        MEM_TEL["bot_memory_telemetry_events\n4层命中 / 6护栏拦截与误杀 / Tidy-up 撤销率"]
        UNPRICED["unpriced_runs 四类根因诊断\n缺定价 / OAuth订阅 / 中断无结果 / 别名失配"]
        METRICS_API["POST /api/v1/metrics/intelligence_loop\nPOST /api/v1/metrics/unpriced_runs_diagnose"]
        FLYWHEEL["eval_flywheel_exports + CI 确定性门禁\n失败/多次重试/熔断样本 -> 脱敏 -> evals/"]
    end

    subgraph TrackB["Track B: smart_routing 灰度降本 + 自动回退熔断 (RFC 0001)"]
        CANARY["Canary & Opt-In Policy\nrollout_percent + project_opt_in + 粘性哈希"]
        PHASE["Phase/Difficulty Router\n读代码/跑命令/样板 -> fast_profile\n拆解/诊断/终审 -> 锁定 deep_profile"]
        BREAKER["Routing Circuit Breaker\n重试率上升或总花费反升 -> 自动回切强模型\n写入 routing_circuit_breaks + 负样本线索"]
    end

    subgraph TrackC["Track C: 对话流 Inline Visuals + 低摩擦 Onboarding (Web + RFC 0003)"]
        VISUAL["Inline Visuals Sandbox\n::looper-visual / ```looper-visual\n严格 CSP iframe + 明暗 Token 同步 + 高度自适应"]
        ONBOARD["Chat-as-Config Onboarding\n1步建 Bot -> 首轮任务沉淀 SOUL.md 草案卡\n+ 缺授权/渠道内联 Connect/Setup 卡片"]
        CLIENTS["RFC 0003 并行客户端适配\nmacOS Desktop (Quick Ask/Popout)\niOS LooperKit (Codable 兼容 + 降级卡片)"]
    end

    MEM_TEL --> METRICS_API
    UNPRICED --> METRICS_API
    BREAKER -->|"熔断事件聚合"| METRICS_API
    BREAKER -->|"生成负样本线索"| FLYWHEEL
    METRICS_API -->|"成本复盘/记忆健康卡片"| VISUAL
    CANARY --> PHASE --> BREAKER
    VISUAL --> CLIENTS
    ONBOARD --> CLIENTS
```

---

## 3. Track A：4 层 Bot 记忆 & Tidy-up 实盘观测看板 + 失败样本转 Eval 飞轮（Migration `2890`）

### 3.1 统一观测聚合接口（`/api/v1/metrics/intelligence_loop`）

在既有 `looper/agents/v1_domains/metrics.py` 域下保持原有 4 个端点不变，新增独立域文件 `looper/agents/v1_domains/intelligence_loop.py`（避免与 Track B/C 共享路由文件产生冲突）与纯聚合引擎 `looper/agents/intelligence_loop_metrics.py`、`looper/db/intelligence_loop.py`：

1. **`POST /api/v1/metrics/intelligence_loop`**（`risk="read"`, `operator_only=True`, `ActionLevel.INSIDE`）
   - 请求入参：`{ days: int = 7 (1..90), project_id?: str, bot_id?: str }`
   - 响应闭集结构（复用 `metrics.py` 既有纯计算函数与 Wilson 95% 区间口径，样本不足标 `insufficient: true`）：
     - `window`: `{ start, end, days, comparison_start, comparison_end }`
     - `task_quality`:
       - `first_pass_rate`: 复用 `metrics.step_first_pass_rate`（含 `n`, `k`, `value`, `wilson` 或 `insufficient`）
       - `mean_attempts_per_accepted`: 复用 `metrics.step_attempts_per_accepted`（含 `mean` 与 `1/2/3/4+` 分布）
       - `cost_per_completed_task`: `{ provider_priced: { mean_usd, n_known, unknown, cost_status }, equivalent: { ... } }`
       - `unpriced_runs`: `{ total, rate, by_cause: { missing_catalog_price, subscription_oauth, aborted_no_result, model_alias_mismatch }, top_offenders: [...] }`
     - `bot_memory`:
       - `hit_rate`: `{ eligible_turns, injected_turns, ratio, by_tier: { tier1_soul, tier2_hot_memory, tier3_topic, tier4_archive }, avg_injected_chars, budget_utilization_ratio }`
       - `guardrails`: `{ total_events, by_guardrail: { secret_detected, provenance_stamped, protected_line_restored, bulk_delete_restored, path_stale_flagged, resurrection_blocked, concurrent_conflict, burst_barrier_blocked }, false_positive_overrides, false_positive_rate }`
       - `tidy_up`: `{ runs_total, runs_applied, runs_skipped, actions_total: { merge, retire, demote, journal_migrate, operator_chat_add }, batches_applied, batches_undone, undo_rate }`
     - `smart_routing_health`（松耦合只读读取 `routing_circuit_breaks` 表与 `llm_records` 路由标注）：
       - `routed_turns`, `fast_share`, `active_open_circuits`, `circuit_breaks_in_window`, `estimated_savings_usd`（仅在 `cost_status == "known"` 时计算，否则 `null`）
     - `eval_flywheel`:
       - `captured_cases_total`, `exported_repo_cases_total`, `last_smoke_pass_rate`, `pending_circuit_break_leads`

2. **`POST /api/v1/metrics/unpriced_runs_diagnose`**（`risk="read"`, `operator_only=True`, `ActionLevel.INSIDE`）
   - 专门面向近期实盘出现的 **`unpriced_runs > 0`** 诊断与一键止血定位入口；
   - 查询窗口内 `llm_records` 中 `status <> 'running' AND cost_usd IS NULL` 的记录，关联 `llm_models`、`llm_providers` 与 `agent_profiles`，按确定性规则归类到 4 个互斥根因桶：

| 根因码 (`cause`) | 判定依据（零 LLM 确定性规则） | 返回的定位信息与修复建议 (`remediation`) |
| --- | --- | --- |
| `missing_catalog_price` | 对应 `provider_id` 为 API 计费账户（非 OAuth 订阅），记录正常结束且有 `input_tokens`/`output_tokens`，但 `llm_models` 与 `BUILTIN_PRICES` 均缺少完整四字段定价 | 返回 `(provider_id, model, count, total_tokens)` + 深链 `#settings/providers` 提示补齐四字段定价 |
| `subscription_oauth` | 对应 `provider_id` 为 OAuth/订阅类型（如登录态运行时）且未配置等效价或 `0.0` 四字段价格，导致 `CostStatus.SUBSCRIPTION_UNPRICED` | 标明「订阅运行不计入美元」，提示在 Provider/Model 目录确认 `0.0` 或等效单价口径，避免污染 `unknown` 告警 |
| `aborted_no_result` | `status IN ('failed', 'cancelled', 'interrupted', 'timeout')` 且 `input_tokens IS NULL AND output_tokens IS NULL`（进程在收到终态 `result` 事件前崩溃/被杀/断网） | 返回 `agent_kind`、错误摘要分布与最近 10 条 `record_id`/`task_id` 跳转链接，便于排查超时/中断根因 |
| `model_alias_mismatch` | 运行时回传的 `llm_records.model` 带日期后缀或网关前缀（如 `provider/model-YYYYMMDD`），未能命中 `llm_models` 归一化键 | 返回原始 `reported_model` 与最接近的已配置目录模型名，提示在模型目录补充别名或规范化映射 |

### 3.2 Bot 4 层记忆命中、6 护栏误杀与 Tidy-up 遥测埋点

- 在 `looper/agents/bot_memory.py` 读注入路径（`render_bot_memory_prompt` / `get_prompt_memory`）与写路径（`write_bot_memory`）中，以 **异步非阻塞 + 500ms 有界超时 Fail-Open** 写入 `bot_memory_telemetry_events`（读/写遥测失败绝不阻断主对话）：
  - `event_kind = "prompt_inject"`：记录 `bot_id`, `session_key`, `tier`, `injected_chars`, `hit`（`true`/`false`）；
  - `event_kind = "guardrail_event"`：把 6 道护栏产出的结构化事件同步落入遥测表，便于按 `guardrail_code` 聚合；
  - `event_kind = "false_positive_override"`：当操作者在 24 小时内通过 `bot_memories.update` 或 `bot_memories.undo` 显式撤回/覆写了某次护栏自动放回或拦截（例如放回的行被操作者再次删除并带 `actor='operator'`），自动记一条 `false_positive_override`，用于量化护栏误杀率；
  - `event_kind = "tidy_run"` / `"tidy_undo"`：由 `looper/agents/bot_memory_tidy.py` 与 `bot_memories.undo` 记录每次凌晨 3 点 Tidy-up 的提炼计数与撤销批次，计算 `undo_rate = batches_undone / max(1, batches_applied)`。

### 3.3 失败/多次重试样本一键转 `evals/` 回归用例飞轮与 CI 门禁

扩展 `looper/agents/eval_flywheel.py`（保持既有 `.local/eval_flywheel/` 接口 100% 向后兼容）并新增两个操作：

1. **`POST /api/v1/eval_flywheel/export_task_case`**（`risk="write"`, `operator_only=True`, `ActionLevel.MACHINE`）
   - 输入：`{ task_id?: str, circuit_break_id?: str, target_mode: "local_only" | "repo_evals" = "local_only", title?: str, expected_patterns?: str[], forbidden_patterns?: str[], target_playbook_slug?: str }`
   - 流程：
     1. 自动从 `tasks`、`step_attempts`（筛选失败或 `attempts >= 2` 重试步骤）或 `routing_circuit_breaks` 拉取最小复现上下文（目标摘要、错误签名、失败原因、重试轨迹）；
     2. 执行 **强制多阶段脱敏管线**：`strip_ansi` → `redact` → `redact_diagnostic` → `_LOCAL_ABS_PATH_RE` → 邮箱/内网域名/Token 二次正则扫描；若脱敏后仍命中敏感模式，Fail-Closed 拒绝导出并返回 `400 redaction_failed`；
     3. 写入 `<runtime_root>/.local/eval_flywheel/<case_id>.json`，当 `target_mode == "repo_evals"` 时（仅限显式配置仓库工作区路径且路径在 `evals/prompt_regression/flywheel_cases/` 内，`O_NOFOLLOW` 防穿越），同步输出符合 `evals/prompt_regression/flywheel_cases/schema.json` 的脱敏 JSON 用例，并在 PG `eval_flywheel_exports` 表记账（记录 `redaction_sha256`、`source_kind`、`source_ref`、`export_path`）。
2. **`POST /api/v1/eval_flywheel/list_exports`**（`risk="read"`, `operator_only=True`, `ActionLevel.INSIDE`）
   - 列出已导出用例及最近一次确定性冒烟/CI 门禁状态。
3. **确定性 CI 门禁（`tests/test_eval_flywheel_ci_gate.py`）**：
   - 零 LLM 成本，纳入标准 `pytest` 与 GitHub Actions PR 必跑套件；
   - 遍历 `evals/prompt_regression/flywheel_cases/*.json` 执行三项硬检查：
     1. JSON Schema 闭集校验（必填字段、`case_id` 正则、至少 1 条 `expected_patterns` 或 `forbidden_patterns`）；
     2. 公开仓隐私红线扫描（零本地绝对路径 `/Users/` `/home/` `/tmp/`、零 `Bearer`/API Key/Cookie、零私密域名）；
     3. 对所有绑定 `target_playbook_slug` 或 `contract_target` 的用例运行确定性契约断言，任何回归立即标红阻断 PR。

### 3.4 前端实盘观测看板（`web/src/components/intelligence-loop-dashboard.tsx`）

- 挂载在 Dashboard / 监控分析页（按需懒加载，仅打开该选项卡时调用 `/api/v1/metrics/intelligence_loop`，零全局启动请求）；
- 默认折叠低频诊断明细（遵循 UX 注意力降噪原则）：
  - 顶层 KPI 卡片：一次通过率（附 Wilson 区间）、平均尝试次数、单任务花费（附 `unpriced_runs` 告警徽章，点击展开四类根因诊断抽屉与直达修复链接）、Bot 记忆命中率、护栏误杀率、Tidy-up 撤销率；
  - 底部「失败 / 重试 / 熔断负样本」列表：每条支持一键点击「脱敏转 Eval 用例」，直接调用 `eval_flywheel.export_task_case` 并回显脱敏摘要与导出路径。

---

## 4. Track B：`smart_routing` 灰度降本引擎与自动回退熔断（严格遵循 RFC 0001）

### 4.1 RFC 0001 强制合规设计

1. **零硬编码模型/运行时**：`smart_routing` 仅保存和解析操作者已在 `agent_profiles` 中配置好的 `profile_id`（`fast_profile_id`、`standard_profile_id`、`deep_profile_id`），保存时逐一调用 `model_use_settings._check_compatible(use_id, profile_id)` 校验能力匹配与四字段定价（`price_blocks_cap`），不兼容立即 `400 invalid` 拒绝，不推迟到运行时失败；
2. **显式可见与跨运行时边界守卫**：
   - 每次分流降级或熔断回切均通过 `looper/agents/fallback_policy.py`（`describe()`、`event()`）记录到运行记录与事件流，在 `model_uses.list` 和任务详情中可见实际使用的 `profile_id`、`routing_tier` 与 `routing_reason`；
   - 若目标 `fast_profile_id` 与基线 Profile 跨越 `runtime.type` 或 `provider.id` 且 `model_uses.cross_runtime_fallback == "refuse"`，分流引擎自动拒绝跨运行时降级并停留在基线 Profile（记录 `reason="cross_runtime_refused"`），绝不静默越界；
3. **默认关闭（Zero Default Drift）**：`enabled = false`、`rollout_percent = 0`、`project_opt_in = {}` 时，执行链路与现有行为逐字节一致。

### 4.2 灰度配置模型、粘性分流与阶段锁定策略

扩展 `SmartRoutingConfig`（仍持久化于 `system_settings["routing.smart_tiers"]`，向后兼容旧版 4 字段 JSON）：

```json
{
  "enabled": false,
  "rollout_percent": 0,
  "fast_profile_id": null,
  "standard_profile_id": null,
  "deep_profile_id": null,
  "project_opt_in": {
    "proj_example": {
      "enabled": true,
      "rollout_percent": 25,
      "fast_profile_id": null,
      "deep_profile_id": null
    }
  },
  "phase_policy": {
    "allow_fast_phases": ["read_code", "run_command", "boilerplate_edit", "status_lookup"],
    "lock_deep_phases": ["plan_decompose", "diagnosis", "final_review", "security_or_migration"]
  },
  "circuit_breaker": {
    "enabled": true,
    "window_days": 14,
    "min_samples": 10,
    "max_retry_rate_delta": 0.10,
    "max_first_pass_drop": 0.10,
    "max_cost_inversion_ratio": 1.05,
    "cooldown_hours": 24
  }
}
```

#### 确定性路由决策管道（`looper/agents/smart_routing_engine.py`）

执行顺序严格如下（任一步骤拦截即明确返回原因码）：

1. **总开关与项目 Opt-In 门控**：
   - 若 `project_id` 在 `project_opt_in` 中显式配置，以项目级 `enabled` 与 `rollout_percent` 为准；否则回落全局 `enabled` 与 `rollout_percent`；若 `enabled == false` 或 `rollout_percent == 0`，返回 `routed=False, reason="disabled"`。
2. **强模型硬锁定阶段（永不降级）**：
   - `use_id IN {"planner", "reviewer", "gate", "advisor"}` 或 `phase IN lock_deep_phases` 或 `prior_failures >= 1` 或 `has_stack_trace == True`：强制锁定 `deep_profile_id`（未配置则保持原基线强模型 Profile），返回 `tier="deep", reason="phase_locked_deep"`。
3. **熔断器状态检查（Fail-Safe 回切强模型）**：
   - 查询 `routing_circuit_breaks` 中 `(project_id, use_id)` 是否存在 `state = 'open'` 的活跃熔断记录；若存在（未人工复位且未过冷却期或未显式半开），强制回切 `deep_profile_id` / 基线强模型，返回 `routed=False, reason="circuit_breaker_open"`。
4. **粘性灰度桶判定**：
   - 计算确定性哈希 `bucket = int(sha256(f"{project_id}:{task_id}:{use_id}".encode()).hexdigest()[:8], 16) % 100`；
   - 若 `bucket >= effective_rollout_percent`，返回 `routed=False, reason="canary_holdout"`（同时作为同窗口对照组样本参与熔断器对比！）。
5. **复杂度与阶段匹配**：
   - 调用 `classify_turn_complexity(...)`；仅当 `decision.tier == "fast"` 且 `phase IN allow_fast_phases` 时路由至 `fast_profile_id`；`standard` 路由至 `standard_profile_id`；`deep` 路由至 `deep_profile_id`。
6. **兼容性与跨运行时边界校验**：
   - 校验目标 Profile 仍存在、已启用、满足 `use_id` 的 `Requirement` 集合且不违反 `cross_runtime_fallback`，否则回退基线并记录类型化原因。

### 4.3 核心护栏：自动回退熔断器（防「省小钱亏大钱」）

新增 `looper/agents/smart_routing_circuit.py` 与纯 DB 存取 `looper/db/smart_routing_circuit.py`：

1. **真实信号采集与对照组口径**：
   - 每次步骤结束（`step_attempts` 落盘）与任务终态（`task_outcomes` 落盘）异步触发轻量评估（或由定时任务每 15 分钟增量评估），按 `(project_id, use_id)` 对比窗口内（默认 `14d`）：
     - **实验组（`routed_fast`）**：经灰度命中分流到 `fast_profile_id` 的步骤/任务；
     - **对照组（`baseline`）**：同项目 `canary_holdout` 或灰度前同阶段基线强模型步骤/任务。
2. **双触发条件（任一命中即熔断）**：
   - 前置样本门禁：`routed_n >= min_samples`（默认 `10`）且 `baseline_n >= min_samples`（防止小样本抖动误熔断）；
   - **条件 1 — 质量/重试退化**：
     - `routed_retry_rate - baseline_retry_rate > max_retry_rate_delta`（默认 `+0.10`），**或**
     - `baseline_first_pass_rate - routed_first_pass_rate > max_first_pass_drop`（默认 `+0.10`）；
   - **条件 2 — 总花费反升（「省小钱亏大钱」）**：
     - 仅当实验组与对照组均满足 `cost_status == "known"`（零 `unpriced_runs` 污染）时评估；
     - 若 `routed_mean_task_cost_usd > baseline_mean_task_cost_usd * max_cost_inversion_ratio`（默认 `1.05`，即弱模型多轮返工导致单任务总花费反超基线 5%+），立即触发 `trigger_reason = "cost_inversion"`。
3. **熔断动作与负样本线索闭环**：
   - 原子写入 `routing_circuit_breaks`（`state = 'open'`），记录 `project_id`, `use_id`, `from_profile_id`, `fallback_profile_id`, `trigger_reason`, `routed_retry_rate`, `baseline_retry_rate`, `routed_mean_cost_usd`, `baseline_mean_cost_usd`, `sample_size`, `sample_task_ids_json`；
   - 立即将后续所有该 `(project_id, use_id)` 请求 100% 回切至强模型 Profile，通过 `fallback_policy.event()` 记录显式回切事件并推送告警通知；
   - 自动抽取导致退化的 Top 3 多次重试任务 ID 写入 `sample_task_ids_json` 与 `eval_lead_status = 'pending'`，供 Track A 看板与 `eval_flywheel.export_task_case(circuit_break_id=...)` 一键转为回归 Eval 负样本；
   - 熔断器不会在冷却期后静默自动全量恢复：需操作者显式调用 `POST /api/v1/smart_routing/circuit_reset`（支持 `half_open` 5% 探针或 `closed` 复位），避免反复抖动。

### 4.4 Track B 新增/扩展 API 契约（`looper/agents/v1_domains/smart_routing_and_eval.py`）

- 扩展既有 `smart_routing.get` / `smart_routing.update` / `smart_routing.preview`（新增 `rollout_percent`、`project_opt_in`、`phase_policy`、`circuit_breaker` 字段，完全向后兼容旧请求体）；
- 新增 `POST /api/v1/smart_routing/circuits_list`（`risk="read"`, `operator_only=True`, `ActionLevel.INSIDE`）：按项目/状态列出熔断记录、指标对比快照与待转 Eval 负样本线索；
- 新增 `POST /api/v1/smart_routing/circuit_reset`（`risk="write"`, `operator_only=True`, `ActionLevel.INSIDE`）：操作者复位或转 `half_open`（带 `reason` 审计记录）；
- 新增 `POST /api/v1/smart_routing/evaluate_circuits`（`risk="write"`, `operator_only=True`, `ActionLevel.INSIDE`）：支持手动/测试触发确定性熔断窗口评估。

---

## 5. Track C：AI-Native 原生交互表达——对话流内嵌动态可视化（Inline Visuals）+ 低摩擦首轮 Onboarding

### 5.1 对话流内嵌动态可视化（Inline Visuals）

#### 5.1.1 协议契约（双形态解析，向后兼容）

新增 `web/src/lib/inline-visuals.ts`，在对话消息渲染层识别以下两种等价协议（同时兼容流式输出，未闭合前展示紧凑骨架占位，绝不闪烁报错）：

1. **结构化代码块围栏（推荐，Markdown 原生兼容）**：
   ````markdown
   ```looper-visual {"kind":"cost_review","title":"7天成本与一次通过率复盘","height":320}
   <div class="lv-card">...</div>
   ```
   ````
2. **单行指令语法（用于预置模板或引用结构化数据）**：
   ```markdown
   ::looper-visual{kind="chart" title="Token 成本对比" template="bar_comparison" height="280"}
   ```
3. **SSE / 聊天消息结构化扩展载荷（`inline_visual` block）**：
   - 后端（如成本复盘工具、架构对比响应）也可在消息 `metadata.inline_visuals[]` 中附带 `{ visual_id, kind, title, html?, template?, data?, initial_height }`，Web/Desktop/iOS 均按同一 Schema 消费。

#### 5.1.2 安全沙箱与宿主明暗主题 Token 联动（`web/src/components/inline-visual-card.tsx`）

直接复用并升级 W14-A `web/src/lib/artifacts.ts` 的 `ARTIFACT_IFRAME_CSP` 与 `sanitizeArtifactHtml()`：

1. **零信任 CSP 沙箱**：
   - 强制 `<iframe sandbox="allow-scripts" srcDoc={srcDoc} referrerpolicy="no-referrer" />`；
   - **严禁** `allow-same-origin`、`allow-top-navigation`、`allow-popups`、`allow-forms`；
   - CSP 强制注入文档 `<head>` 首位：`default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none';`，确保 **0 外网请求**、**0 宿主 Cookie/Storage 接触**。
2. **宿主明暗主题 Token 实时联动**：
   - `buildInlineVisualSrcDoc()` 在 `<style data-looper-visual-tokens="1">` 中注入完整语义 CSS 变量（`--lv-bg`、`--lv-surface`、`--lv-fg`、`--lv-muted`、`--lv-border`、`--lv-accent`、`--lv-success`、`--lv-warning`、`--lv-danger`）以及 `html[data-theme="dark"|"light"]`；
   - 宿主通过 `MutationObserver` 监听 `document.documentElement[data-theme]` 变更，向 iframe 单向发送 `postMessage({ type: "looper-visual:theme", token, theme })`，iframe 内轻脚本即时切换 `data-theme` 与变量值，无需重建 iframe 丢状态。
3. **安全尺寸自适应与防撑爆**：
   - iframe 内 `ResizeObserver` 监听 `document.body.scrollHeight`，携带一次性随机 `token` 回传 `parent.postMessage({ type: "looper-visual:resize", token, height }, "*")`；
   - 宿主严格校验 `event.source === iframe.contentWindow && event.data.token === token`，并将高度钳制在 `[120, 720]` px（超出显示内部滚动或一键「展开到 Artifacts 画布」）；
   - 卡片顶栏提供轻量操作：`展开到画布`、`查看源码`、`折叠/展开`、`全双语标签（zh/en）`，默认高度紧凑不抢占对话流注意力。

### 5.2 低摩擦「对话即配置」首轮 Onboarding

#### 5.2.1 跳过大表单：1 步快速创建 Bot

- 在 `#employee`（`digital-employee-hub.tsx`）与 `#work` 侧栏新建入口，当 `onboarding.chat_config.enabled = true` 时，默认弹出轻量 **Quick Create 模态框（`web/src/components/bot-quick-onboarding-modal.tsx`）**：
  - 仅需 1 个自然语言输入框：「你想让这个数字员工帮你负责什么？」+ 可选名称/图标预设（其余字段采用安全默认值：`tools="tasks"`, `task_scope="own"`, `routing_mode="explicit_only"`）；
  - 保留「切换到完整高级表单」链接（直达原 `ManagerForm`），同时 **100% 保持 `#settings/managers` 原有 DOM 结构与可访问标签不变**，确保所有 `test_*_manager*_browser.py` 零回归；
  - 创建成功后自动跳转到 `#work` 并打开该 Bot 的首轮对话，同时在 Bot 元数据写入 `onboarding_state = "awaiting_first_task"`（存于 `system_settings` 或 `managers` 扩展配置，零侵入表结构变更）。

#### 5.2.2 首轮真实任务后自动沉淀 `SOUL.md` 草案（人工一键确认）

新增轻量后端模块 `looper/agents/chat_onboarding.py` 与 API 域 `looper/agents/v1_domains/chat_onboarding.py`：

1. **触发时机**：当处于 `awaiting_first_task` 的 Bot 完成首轮真实任务或至少 2 轮有效操作者对话后，自动触发一次后台异步草案合成（**复用 RFC 0001 已注册用点 `memory_draft`**，严格 `NO_TOOLS` + `NOT_GATEWAY_TRANSLATED` + 90s 超时 + `$0.05` 上限，绝不硬编码模型、绝不自动覆盖线上配置）；
2. **输出结构**：生成结构化 `SOUL.md` 草案（岗位使命、核心边界、沟通偏好、建议首条 `[protected]` 规则），经 `bot_memory_guardrails.check_no_secrets()` 脱敏校验后，作为 `soul_draft_card` 推送到该 Bot 对话流；
3. **交互式确认卡片（`web/src/components/inline-onboarding-card.tsx`）**：
   - 在对话流内渲染紧凑的「`SOUL.md` 草案已生成」卡片（展示行级 Diff 预览）；
   - 操作者点击 **`确认并写入 SOUL.md`** → 调用 `POST /api/v1/onboarding/apply_soul_draft`（`risk="write"`, `operator_only=True`, `ActionLevel.MACHINE`），更新 `managers.system_prompt` 与 `bot_memories["SOUL.md"]` 并将 `onboarding_state` 置为 `"completed"`；
   - 操作者也可点击 **`编辑后应用`** 或 **`暂不需要`**（`POST /api/v1/onboarding/dismiss_soul_draft`）。

#### 5.2.3 缺连接器 / 渠道授权时对话流内联 Connect / Setup 卡片

1. **后端确定性检测与事件发射**：
   - 在 `chat_onboarding.py` 提供 `detect_setup_gap(...)` 纯函数：当 Bot 回合中检测到未绑定渠道（Lark/Telegram）、未绑定项目工作区、Vault 只读未开启或缺失指定 Skill/MCP 时，产出类型化 `setup_card` 载荷：
     ```json
     {
       "card_id": "sc_a1b2c3d4e5f6",
       "kind": "connect_channel | bind_project | enable_vault_read | install_skill",
       "title_zh": "绑定飞书/Telegram 渠道以接收异步通知",
       "title_en": "Connect a Lark or Telegram channel for async updates",
       "summary_zh": "当前数字员工尚未绑定外部通知渠道。",
       "summary_en": "This Bot has no notification channel bound yet.",
       "action": {
         "type": "inline_api | navigate",
         "operation": "managers.update",
         "target_hash": "#employee/bindings",
         "payload_preview": {}
       }
     }
     ```
2. **前端内联渲染与安全边界**：
   - `InlineSetupCard` 直接渲染在对话流消息下方，提供「立即配置 / 绑定」主按钮与「忽略」次按钮；
   - **权限红线**：所有写动作仅在 `Audience.OPERATOR`（操作者控制台/私聊）渲染且走标准 `callV1` / `confirmV1` 确认链路；共享群聊与只读移动端令牌一律隐藏写操作按钮（仅展示只读提示）。

### 5.3 RFC 0003 多端异步适配分流方案（macOS Desktop & iOS）

遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)，Track A/B/C 服务端契约冻结后，按以下矩阵异步并行派发原生客户端适配子 Agent：

| M3 轨道 | macOS Desktop (`desktop/`) | iOS (`mobile/ios/`) |
| --- | --- | --- |
| **Track A**（观测看板 + Eval 飞轮） | **可选（低优）**：主工作台通过 Electron `workspaceView` 原生渲染 Web 看板；仅按需在 `fleet-pulse.ts` 增加 `unpriced_runs` 轻量计数徽章（向后兼容旧版服务端缺省字段）。 | **跳过（无需改动）**：操作者级实盘分析与本地 `evals/` 仓库导出属桌面运维能力，不在移动端导航暴露；PR 说明按 RFC 0003 §3.2 显式注明。 |
| **Track B**（`smart_routing` 灰度 + 熔断） | **可选（低优）**：仅在 `notification-policy.ts` 支持 `routing_circuit_break` 告警通知类型；设置页通过 `workspaceView` 复用 Web UI。 | **跳过（无需改动）**：路由灰度与熔断配置属操作者控制台运维功能，iOS 保持零侵入（只读忽略未知事件类型）。 |
| **Track C**（Inline Visuals + Chat Onboarding） | **必需派发（`codex/m3-track-c-desktop`）**：`desktop/` 需确保 Quick Ask 弹窗与 Popout 窗口支持 `inline-visual` 安全 CSP 沙箱卡片渲染与 `setup_card` 深链跳转（不放宽 `webPreferences` 沙箱，严禁暴露 `window.looperDesktop` 给可视化 iframe）。 | **必需派发（`codex/m3-track-c-ios`）**：`LooperKit` 新增可选 `Codable` 模型 `InlineVisualBlock` 与 `SetupCardBlock`（旧版服务端缺省字段静默解码为 `nil`）；`LooperApp` 对 `inline_visual` 提供零外网受限预览或原生摘要卡片，对 `setup_card` 仅展示只读状态提示（移动端只读安全边界）。 |

---

## 6. 三条并行实现轨道精确文件边界表与依赖关系

### 6.1 零文件重叠边界矩阵

| 轨道 | 独占新建文件 | 独占修改文件 | 严禁触碰目录/文件 |
| --- | --- | --- | --- |
| **Track A**<br>观测看板 + Eval 飞轮<br>（Migration `2890`） | - `looper/db/migrations/intelligence_loop_observability.py`<br>- `looper/db/intelligence_loop.py`<br>- `looper/agents/intelligence_loop_metrics.py`<br>- `looper/agents/v1_domains/intelligence_loop.py`<br>- `evals/prompt_regression/flywheel_cases/schema.json`<br>- `web/src/components/intelligence-loop-dashboard.tsx`<br>- `web/src/components/intelligence-loop-dashboard.test.tsx`<br>- `web/src/lib/api-intelligence-loop.ts`<br>- `tests/test_intelligence_loop_metrics_db.py`<br>- `tests/test_unpriced_runs_diagnose_db.py`<br>- `tests/test_eval_flywheel_ci_gate.py` | - `looper/agents/bot_memory.py`（仅追加 Fail-Open 遥测写入钩子）<br>- `looper/agents/bot_memory_tidy.py`（仅追加 Tidy 遥测钩子）<br>- `looper/agents/eval_flywheel.py`（新增 `export_task_case`）<br>- `looper/agents/v1_domains/__init__.py`（注册 `intelligence_loop` 域）<br>- `web/src/pages/dashboard.tsx`（挂载懒加载观测面板 Tab）<br>- `tests/operation_levels.json`（仅追加 Track A 操作项） | - `looper/agents/smart_routing*.py`<br>- `looper/agents/v1_domains/smart_routing_and_eval.py`<br>- `web/src/lib/artifacts.ts`<br>- `web/src/components/markdown.tsx`<br>- `web/src/pages/work.tsx`<br>- `web/src/pages/digital-employee-hub.tsx`<br>- `desktop/**`, `mobile/ios/**` |
| **Track B**<br>`smart_routing` 灰度 + 熔断<br>（RFC 0001） | - `looper/db/smart_routing_circuit.py`<br>- `looper/agents/smart_routing_engine.py`<br>- `looper/agents/smart_routing_circuit.py`<br>- `web/src/components/smart-routing-settings.tsx`<br>- `web/src/components/smart-routing-settings.test.tsx`<br>- `web/src/lib/api-smart-routing.ts`<br>- `tests/test_smart_routing_canary.py`<br>- `tests/test_smart_routing_circuit_breaker_db.py` | - `looper/agents/smart_routing.py`（扩展 `SmartRoutingConfig`）<br>- `looper/agents/v1_domains/smart_routing_and_eval.py`（扩展配置 + 新增熔断端点）<br>- `looper/agents/agent_settings.py`（仅在 Profile 解析点接入受门控的 `smart_routing_engine`）<br>- `web/src/pages/settings.tsx`（挂载路由设置子块）<br>- `tests/operation_levels.json`（仅追加 Track B 操作项） | - `looper/db/migrations/*`<br>- `looper/agents/bot_memory*.py`<br>- `looper/agents/eval_flywheel.py`<br>- `looper/agents/intelligence_loop_metrics.py`<br>- `web/src/components/markdown.tsx`<br>- `web/src/pages/work.tsx`<br>- `web/src/pages/digital-employee-hub.tsx` |
| **Track C**<br>Inline Visuals + Chat Onboarding<br>（Web + RFC 0003） | - `looper/agents/chat_onboarding.py`<br>- `looper/agents/v1_domains/chat_onboarding.py`<br>- `web/src/lib/inline-visuals.ts`<br>- `web/src/lib/inline-visuals.test.ts`<br>- `web/src/components/inline-visual-card.tsx`<br>- `web/src/components/inline-visual-card.test.tsx`<br>- `web/src/components/bot-quick-onboarding-modal.tsx`<br>- `web/src/components/inline-onboarding-card.tsx`<br>- `web/src/components/inline-onboarding-card.test.tsx`<br>- `tests/test_chat_onboarding.py` | - `looper/agents/v1_domains/__init__.py`（注册 `chat_onboarding` 域）<br>- `web/src/components/markdown.tsx`（识别 `looper-visual` 围栏/指令）<br>- `web/src/components/work-conversation.tsx`（渲染内联 Visual / SOUL 草案 / Setup 卡）<br>- `web/src/pages/digital-employee-hub.tsx`（挂载受门控的 Quick Create 入口）<br>- `tests/operation_levels.json`（仅追加 Track C 操作项）<br>- *异步子 Agent 独立分支*：`desktop/**`、`mobile/ios/**` | - `looper/db/migrations/*`<br>- `looper/agents/bot_memory*.py`<br>- `looper/agents/smart_routing*.py`<br>- `looper/agents/metrics*.py`<br>- `looper/agents/eval_flywheel.py`<br>- `web/src/pages/dashboard.tsx`<br>- `web/src/pages/settings.tsx`<br>- `web/src/components/managers-settings.tsx`（保留 `#settings/managers` 原 DOM） |

> **共享注册点合并说明**：仅 `looper/agents/v1_domains/__init__.py` 与 `tests/operation_levels.json` 为标准按行追加注册表；各轨道采用独立新域与字母序追加，Git 自动合并冲突概率极低，按合入顺序简单 rebase 即可。

### 6.2 轨道依赖关系（DAG）

```mermaid
flowchart LR
    M3_ERD["M3 ERD (本 PR)"] --> TA["Track A\nMigration 2890 + 观测看板 + Eval 飞轮"]
    M3_ERD --> TC["Track C\nInline Visuals + Chat Onboarding (Web)"]
    TA -->|"提供 routing_circuit_breaks 表\n(零 Python 模块耦合)"| TB["Track B\nsmart_routing 灰度 + 自动熔断"]
    TC -->|"契约冻结后异步并行 (RFC 0003)"| TC_DESK["Track C-Desktop\nmacOS Quick Ask / Popout"]
    TC -->|"契约冻结后异步并行 (RFC 0003)"| TC_IOS["Track C-iOS\nLooperKit Codable + 降级卡"]
```

- **Track A** 与 **Track C** 完全无依赖，可在 M3 ERD 合入后**立即并行**启动；
- **Track B** 的纯逻辑层（`smart_routing_engine.py`、`smart_routing.py`、前端设置页）可与 Track A **同步并行开发**，待 Track A 的 Migration `2890` 合入后即可 rebase 运行 `test_smart_routing_circuit_breaker_db.py` 集成验收；
- **Track C-Desktop** 与 **Track C-iOS** 在 Track C 服务端/Web 契约冻结后按 RFC 0003 异步并行派发，不阻塞服务端合入。

---

## 7. Migration `2890` 完整 DDL 与 `test_bridge_schema_db.py` 兼容方案

### 7.1 Migration `2890`：`intelligence_loop_observability`（Track A 独占）

新建文件：`looper/db/migrations/intelligence_loop_observability.py`
- `name = "intelligence_loop_observability"`
- `order = pending_order = 2890`
- `_TABLES = ("bot_memory_telemetry_events", "eval_flywheel_exports", "routing_circuit_breaks")`
- 三张表之间**零跨表外键**，且全部采用确定性前缀 `TEXT PRIMARY KEY`（`bmt_*` / `efe_*` / `rcb_*`），不引入任何 `SERIAL` / `BIGSERIAL` 序列，不修改任何存量表结构。

```sql
CREATE TABLE IF NOT EXISTS bot_memory_telemetry_events (
    event_id        TEXT PRIMARY KEY,                -- 'bmt_' || 12位小写hex
    bot_id          TEXT NOT NULL
                    CHECK (char_length(btrim(bot_id)) BETWEEN 1 AND 96),
    event_kind      TEXT NOT NULL
                    CHECK (event_kind IN (
                        'prompt_inject',
                        'guardrail_event',
                        'false_positive_override',
                        'tidy_run',
                        'tidy_undo'
                    )),
    doc_key         TEXT NOT NULL DEFAULT '',
    tier            TEXT NOT NULL DEFAULT ''
                    CHECK (tier IN ('', 'tier1_soul', 'tier2_hot_memory', 'tier3_topic', 'tier4_archive')),
    session_key     TEXT NULL,
    guardrail_code  TEXT NULL,
    outcome         TEXT NOT NULL DEFAULT 'ok'
                    CHECK (outcome IN ('ok', 'hit', 'miss', 'blocked', 'restored', 'applied', 'skipped', 'undone', 'error')),
    injected_chars  INTEGER NOT NULL DEFAULT 0 CHECK (injected_chars >= 0),
    batch_id        TEXT NULL,
    meta_json       JSONB NOT NULL DEFAULT '{}'::jsonb
                    CHECK (jsonb_typeof(meta_json) = 'object'),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_bot_memory_telemetry_bot_kind_time
    ON bot_memory_telemetry_events (bot_id, event_kind, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_bot_memory_telemetry_kind_time
    ON bot_memory_telemetry_events (event_kind, created_at DESC);

CREATE TABLE IF NOT EXISTS eval_flywheel_exports (
    export_id           TEXT PRIMARY KEY,            -- 'efe_' || 12位小写hex
    case_id             TEXT NOT NULL UNIQUE
                        CHECK (char_length(btrim(case_id)) BETWEEN 1 AND 64),
    source_kind         TEXT NOT NULL
                        CHECK (source_kind IN ('correction', 'task_rework', 'incident', 'routing_circuit_break')),
    source_ref          TEXT NOT NULL DEFAULT '',
    task_id             TEXT NULL REFERENCES tasks(id) ON DELETE SET NULL,
    target_mode         TEXT NOT NULL DEFAULT 'local_only'
                        CHECK (target_mode IN ('local_only', 'repo_evals')),
    export_path         TEXT NOT NULL DEFAULT '',
    redaction_sha256    TEXT NOT NULL
                        CHECK (char_length(redaction_sha256) = 64),
    ci_gate_status      TEXT NOT NULL DEFAULT 'pending'
                        CHECK (ci_gate_status IN ('pending', 'passed', 'failed')),
    last_smoke_at       TIMESTAMPTZ NULL,
    created_by          TEXT NOT NULL DEFAULT 'operator',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_eval_flywheel_exports_source_time
    ON eval_flywheel_exports (source_kind, created_at DESC);

CREATE TABLE IF NOT EXISTS routing_circuit_breaks (
    break_id                TEXT PRIMARY KEY,        -- 'rcb_' || 12位小写hex
    project_id              TEXT NOT NULL DEFAULT '__global__'
                            CHECK (char_length(btrim(project_id)) BETWEEN 1 AND 128),
    use_id                  TEXT NOT NULL
                            CHECK (char_length(btrim(use_id)) BETWEEN 1 AND 64),
    state                   TEXT NOT NULL DEFAULT 'open'
                            CHECK (state IN ('open', 'half_open', 'closed')),
    from_profile_id         TEXT NOT NULL
                            CHECK (char_length(btrim(from_profile_id)) BETWEEN 1 AND 128),
    fallback_profile_id     TEXT NOT NULL
                            CHECK (char_length(btrim(fallback_profile_id)) BETWEEN 1 AND 128),
    trigger_reason          TEXT NOT NULL
                            CHECK (trigger_reason IN (
                                'retry_rate_regression',
                                'first_pass_drop',
                                'cost_inversion',
                                'manual_trip'
                            )),
    window_days             INTEGER NOT NULL DEFAULT 14 CHECK (window_days BETWEEN 1 AND 90),
    sample_size             INTEGER NOT NULL DEFAULT 0 CHECK (sample_size >= 0),
    routed_retry_rate       DOUBLE PRECISION NULL,
    baseline_retry_rate     DOUBLE PRECISION NULL,
    routed_mean_cost_usd    DOUBLE PRECISION NULL,
    baseline_mean_cost_usd  DOUBLE PRECISION NULL,
    sample_task_ids_json    JSONB NOT NULL DEFAULT '[]'::jsonb
                            CHECK (jsonb_typeof(sample_task_ids_json) = 'array'),
    eval_lead_status        TEXT NOT NULL DEFAULT 'pending'
                            CHECK (eval_lead_status IN ('pending', 'exported', 'dismissed')),
    opened_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    cooldown_until          TIMESTAMPTZ NULL,
    reset_at                TIMESTAMPTZ NULL,
    reset_by                TEXT NULL,
    reset_reason            TEXT NOT NULL DEFAULT '',
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((state = 'closed') = (reset_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_routing_circuit_breaks_scope_state
    ON routing_circuit_breaks (project_id, use_id, state, opened_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_routing_circuit_breaks_active_scope
    ON routing_circuit_breaks (project_id, use_id)
    WHERE state IN ('open', 'half_open');
```

回滚 DDL（`rollback_ddl`）：
```sql
DROP TABLE IF EXISTS routing_circuit_breaks;
DROP TABLE IF EXISTS eval_flywheel_exports;
DROP TABLE IF EXISTS bot_memory_telemetry_events;
```

### 7.2 `test_bridge_schema_db.py` 零破坏兼容方案（基于源码实证）

对照 `tests/test_bridge_schema_db.py` 与 `looper/db/migrations/__init__.py` 的 5 项硬不变量，Migration `2890` 逐项满足：

1. **Fresh DDL 与 Upgrade DDL 字节级等价**：`apply(conn, *, sql, state) -> bool` 直接执行同一份 `fresh_ddl` 常量并插入 `schema_migrations (name)`，确保历史桥接库（`v2.13.165` / `v2.13.180`）升级后在 `structure(conn)` 上与全新库逐字节一致，且与 `LC_COLLATE`（`C` vs `en_US.utf8`）无关；
2. **零序列漂移（`sequence_state` 兼容）**：三张新表均采用确定性前缀 `TEXT PRIMARY KEY`（`bmt_*` / `efe_*` / `rcb_*`），不引入 `SERIAL`/`BIGSERIAL` 序列，也不在迁移期插入种子行，避免 `sequence_state` 的 `last_value` 断言漂移；
3. **零修改存量观测表**：不改动 `tasks`、`llm_records`、`bot_memories`、`bot_memory_history`、`system_settings` 等任何存量表的列定义与历史数据；
4. **`pending(conn)` 只读幂等**：逐表执行 `SELECT to_regclass($1) IS NOT NULL`，不产生任何副作用（满足 `assert await witness(conn) == before and await structure(conn) == shape`）；
5. **返回类型注解与顺序守卫**：`apply` 显式标注 `-> bool`（通过 `test_every_migration_apply_reports_whether_it_did_work`），`order = pending_order = 2890` 严格大于既有最高迁移号（`2875` / M2 预留 `2880`），不触碰任何历史迁移序。

---

## 8. 受影响冻结快照、默认关闭开关与 RFC 0001 / UX Evaluator 检查清单

### 8.1 默认关闭门控矩阵（`system_settings`）

| 开关键 | 默认值 | 关闭时行为保证 |
| --- | --- | --- |
| `routing.smart_tiers.enabled` | `false` | 执行链路完全跳过分级路由与灰度哈希，100% 沿用既有 `model_uses` 解析链 |
| `ui.inline_visuals.enabled` | `false` | 对话流保持既有 Markdown 代码块渲染，不挂载 `InlineVisualCard` iframe |
| `onboarding.chat_config.enabled` | `false` | `#employee` 与 `#work` 保持既有 `ManagerForm` 入口，不触发首轮 `SOUL.md` 草案合成，不渲染内联 Setup 卡片 |

### 8.2 受影响冻结快照与契约测试清单

- **Prompt 与默认关闭冻结快照**：
  - `tests/test_session_prompt_snapshots.py`
  - `tests/fixtures/manager_surfaces_off.json`、`tests/fixtures/work_mode_off.json`
  - `tests/test_task_drafts_db.py::test_work_mode_off_freeze`
- **API 契约、权限与浏览器守卫**：
  - `tests/operation_levels.json` + `tests/test_tool_levels.py`
  - `tests/test_api_v1_document.py`（OpenAPI 3.1 闭集 Schema、无重名路由）
  - `tests/test_mobile_auth.py`（新增写操作全部纳入 `_READ_ONLY_DENIED_OPS`）
  - `tests/test_gate_pagination_browser.py`（**Browser stand-in guard**：M3 看板与 Inline Visuals 严格懒加载，严禁增加全局启动 `/api/v1/*` 请求）
  - 全部 `tests/test_*_manager*_browser.py`（`#settings/managers` 原 DOM 与可访问标签零破坏）
- **数据库与代码棘轮**：
  - `tests/test_schema_migration_registry.py`、`tests/test_bridge_schema_db.py`
  - `tests/test_asyncio_wait_for_ratchet.py`、`tests/test_async_file_io_ratchet.py`
  - `tests/test_web_source_boundary.py`、`scripts/ci/check_changelog_fragment.py`

### 8.3 RFC 0001 检查清单（Track A / B / C 必查）

- [ ] **零未注册模型调用**：Track A 观测与脱敏为纯确定性计算（0 LLM）；Track B 路由与熔断为纯确定性计算（0 LLM）；Track C 的 `SOUL.md` 草案提炼严格复用已注册用点 `memory_draft`，`tests/test_model_uses.py`、`tests/test_model_launch_ratchet.py`、`tests/test_model_use_launch_sites.py` 全绿；
- [ ] **零硬编码模型/运行时**：`smart_routing` 仅引用操作者配置的 `AgentProfile` ID，保存时经 `_check_compatible()` 强制校验；
- [ ] **零静默回退**：所有灰度分流与熔断回切均通过 `fallback_policy.describe()` / `event()` 显式记录，严格遵守 `model_uses.cross_runtime_fallback`；
- [ ] **默认值零漂移**：未配置安装保持现有行为逐字节一致。

### 8.4 Independent UX Evaluator 门禁清单（Track A / C UI 改动必查）

- [ ] **L1/L2 导航清晰**：实盘观测看板挂载于既有分析视图 Tab，不新增顶层主导航噪声；低摩擦建 Bot 保留「高级表单」逃生舱；
- [ ] **注意力降噪**：`unpriced_runs` 诊断明细、6 护栏分项分布与 Inline Visual 源码默认折叠；卡片高度钳制 `[120, 720]` px；
- [ ] **告警可关闭、可行动**：`unpriced_runs > 0` 徽章与熔断通知均附直达修复链接（如补齐模型四字段定价 / 查看负样本 / 复位熔断），`SOUL.md` 草案卡与 Setup 卡均支持一键「忽略」；
- [ ] **双语与语义主题一致**：100% 通过 `useWorkLocale()` 覆盖 `zh`/`en`，严禁 `dark:*` 与原始 Tailwind 色板类；Inline Visuals iframe 与宿主 `data-theme`（`light`/`dark`）实时同步。

---

## 9. 量化验收门禁与成本/质量回退防线

### 9.1 量化验收门禁

| 轨道 | 验收维度 | 目标阈值 / 验收标准 |
| --- | --- | --- |
| **Track A** | `intelligence_loop` 聚合接口 P95 响应延迟（90 天窗口） | `<= 300ms`（纯 SQL 聚合 + 有界超时） |
| **Track A** | `unpriced_runs > 0` 四类根因归类覆盖率 | `100%`（所有 `cost_usd IS NULL AND status <> 'running'` 记录均有明确 `cause` 与修复提示，绝不静默归零） |
| **Track A** | 失败/重试样本转 `evals/` 脱敏门禁泄露数 | `0`（CI 门禁 `test_eval_flywheel_ci_gate.py` 负例 100% 拦截本地路径与凭证） |
| **Track B** | 强模型锁定阶段（`planner`/`reviewer`/`diagnosis`/`prior_failures >= 1`）误降级率 | `0%`（单测与实盘全覆盖） |
| **Track B** | 自动回退熔断触发准确率（模拟重试率 `+12%` 或总花费反升 `1.10x`） | `100%` 在 1 个评估周期内打开熔断、100% 回切强模型并生成负样本线索 |
| **Track B** | 灰度放量实盘降本目标（开启 `fast` 分流的 opt-in 项目） | 读代码/跑命令/样板阶段单步花费下降 `>= 30%`，且整任务一次通过率波动 `>= -2%`、总花费不反升 |
| **Track C** | Inline Visuals 沙箱安全边界（无 `allow-same-origin`、外网请求数、高度钳制） | 外网请求 `= 0`；非法/无 token `postMessage` 拦截率 `= 100%`；高度严格钳制 `[120, 720]` px |
| **Track C** | 低摩擦 Onboarding 首轮建 Bot 耗时与 `SOUL.md` 草案人工确认率 | 建 Bot 表单必填项从 `>= 8` 项降至 `1` 项；草案 100% 经人工确认落盘、0 自动静默覆盖 |

### 9.2 成本与质量回退防线

1. **三层止损开关（零停机秒级回退）**：
   - 将 `routing.smart_tiers.enabled`、`ui.inline_visuals.enabled`、`onboarding.chat_config.enabled` 置为 `false` 即可瞬间回退至 v2.16.1 基线行为，零重启、零数据丢失。
2. **防「省小钱亏大钱」硬门禁**：
   - 熔断器严格区分 `cost_status == "known"` 与 `unknown`，绝不将未计价运行误算为 `$0` 放行；
   - 一旦熔断打开，拒绝在冷却期结束后静默恢复全量灰度，必须经操作者复核负样本 Eval 后显式 `half_open`（5%）或 `closed` 复位。
3. **数据库安全回滚**：
   - 执行 Migration `2890` 的 `rollback_ddl` 即可干净移除 3 张新表，对所有存量表与历史记录零影响。
