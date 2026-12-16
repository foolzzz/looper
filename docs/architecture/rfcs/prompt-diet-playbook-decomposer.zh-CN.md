# Prompt 瘦身与按需 Playbook 确定性拆解引擎（Prompt Diet & Playbook Decomposer）

> 状态：Implemented
> 目标：在不依赖任何大模型调用的前提下，将冗长单体 `system_prompt` 确定性地拆解为轻量常驻 `SOUL`（默认 `<= 800` 字符）与按需触发的 `Playbooks`，并提供事务级快照落盘、Dry-Run 预览、一键应用与原子回滚能力。

---

## 1. 背景与问题

在数字员工（Manager）的实际使用中，用户往往会把身份定位、安全红线、十几个业务领域的排障步骤、发布流程与检查清单全部堆砌在同一个单体 `system_prompt` 中（动辄 3,000～15,000+ 字符）。这会带来三个直接成本：

1. **首字延迟（TTFT）与每轮固定 Token 税**：单体 `system_prompt` 在每一轮对话都被完整发送，即使当前回合只问一个简单问题，也要为全部无关领域的 SOP 支付输入 Token 费用与上下文解析时间。
2. **注意力稀释与指令冲突**：多领域长流程混杂在常驻提示词中，容易稀释核心身份约束与安全边界的权重。
3. **手工迁移门槛高**：系统已具备按需 `Playbooks` 机制（`looper/agents/playbooks.py`，按关键词与标题相关性在回合内动态注入），但要求用户手工把既有长 Prompt 逐段拆分、提炼关键词并配置 Playbook，迁移成本较高且缺少可逆保护。

本方案设计一条 **100% 确定性、零 LLM 调用（严格遵守 RFC 0001）、Dry-Run 先行、可原子回滚** 的瘦身与拆解链路：

- **常驻 SOUL**：保留核心身份导语与通用安全/边界/原则/风格约束，严格控制在 `max_soul_chars` 以内；
- **按需 Playbooks**：将领域/工作流章节（或超长非核心段落）完整提取为带确定性 `slug` 与 `trigger_keywords` 的 Playbook，在对话命中时按需注入，信息零丢失；
- **原子快照与一键回滚**：任何实际写入前先在单事务内保存完整前态快照，支持随时一键还原至拆解前的精确状态。

---

## 2. 确定性拆解算法（`looper/agents/prompt_diet.py`）

核心入口为纯函数 `analyze_system_prompt(system_prompt, *, manager_id, manager_name, max_soul_chars=800, existing_playbooks=())`，全程不触碰数据库、不发网络请求、不调用模型，相同输入必产生完全一致的输出。

### 2.1 Markdown 结构解析

1. 规范化换行符（`\r\n` → `\n`）并裁剪首尾空白。
2. 状态机扫描行文本，显式跟踪围栏代码块（`` ``` `` 与 `~~~`），忽略代码块内部的 `#` / `##` 伪标题，防止将代码示例误拆为章节。
3. 切分顶层导语（首个 H1/H2 之前的文本）与各个 H1（`# `）/ H2（`## `）章节（嵌套的 H3 及以下小节随父章节保留）。
   - 若文档以单个顶层 H1 开头（前方无导语）且后续跟随多个 H2 章节，则将首个 H1 及其紧邻正文视为核心身份导语，避免把角色总标题误拆成独立 Playbook。
   - 若超长文本（`len > max_soul_chars`）没有任何 H1/H2 标题：优先按 H3（`### `）切分；若仍无标题，则保留首段作为核心导语，将剩余长正文归并为结构化 SOP Playbook，保证纯文本大墙同样可无损瘦身。

### 2.2 核心 SOUL 保留与领域章节归类

每个章节按标题语义进行确定性归类：

- **核心约束章节（保留在 `SOUL`）**：标题匹配通用身份、安全、边界、红线、原则、风格、输出格式、沟通规范等关键词（中英文双语：`边界/红线/安全/原则/风格/身份/定位/沟通/约束/boundary/safety/guardrail/rule/principle/style/identity/persona/soul`），且非明确的流程/排障手册标题。
- **领域/工作流章节（提取为 `Playbook`）**：其余业务领域与流程章节（如 `告警排查`、`代码评审`、`发布流程`、`Incident Triage`、`PR Review Workflow`、`Database Migration` 等）。
- **已精简判定（`already_lean`）**：当 `before_chars <= max_soul_chars` 且不存在可提取的大领域章节（单章长度达到阈值：中文章节 `>= 120` 字符、英文章节 `>= 240` 字符）时，判定 `already_lean = True`，保持原 Prompt 不变且不生成多余 Playbook。
- **超长核心兜底**：若 `before_chars > max_soul_chars` 且所有章节均被归为核心章节导致截断可能丢失正文，算法会把超出预算的后续核心章节同步提取为参考 Playbook，防止指令静默丢失。

### 2.3 边界感知截断与指引行

当存在提取出的 Playbooks 时：

1. 在 `SOUL` 末尾附加一行简洁指引（根据原文是否含中文自动选用中/英文），提示模型详细流程已拆解至按需加载的 Playbooks；
2. 预先扣除指引行长度后再对核心内容做边界感知截断：优先在段落/列表项换行处截断，其次在句末标点（`。！？. ! ? ; ；`）处截断，最后在词边界截断，并清理末尾悬空的孤立标题行；
3. 严格保证 `len(soul_prompt) <= max_soul_chars`。

### 2.4 Playbook 候选规范化

每个提取出的 Playbook 候选包含：

- `slug`：统一以 `diet-` 为前缀，经 `playbooks.normalize_slug` 校验，严格 `<= 64` 字符。纯 ASCII 标题生成可读 kebab-case（如 `diet-incident-triage`）；含中文或超长标题附带确定性短 SHA-256 摘要保证跨次稳定且无碰撞。
- `title`：章节标题。
- `trigger_keywords`：按优先级从「章节标题短语与词元 → 正文加粗词（`**...**` / `__...__`）→ 行内代码词（`` `...` ``）」提取，大小写不敏感去重，上限 24 个。
- `sop_markdown`：该章节完整 Markdown 正文。
- `action`：与当前已存 Playbook 对比得出 `"create"` / `"update"` / `"unchanged"`。

### 2.5 收益指标计算

| 指标 | 计算方式 |
| --- | --- |
| `before_chars` | 原始 `system_prompt` 规范化后的字符数 |
| `after_soul_chars` | 拆解后 `soul_prompt` 字符数 |
| `saved_chars` | `max(0, before_chars - after_soul_chars)` |
| `saved_ratio` | `round(saved_chars / before_chars, 4)`（原文为空时为 `0.0`） |
| `estimated_tokens_saved_per_turn` | `max(0, round(saved_chars / 2.5))`（兼顾中英文混合文本的保守估算） |
| `already_lean` | `before_chars <= max_soul_chars` 且无大领域章节可提取 |

---

## 3. 原子快照与回滚存储

### 3.1 存储位置与上限

- 复用现有 `system_settings` 表，每个 Manager 独立键：`prompt_diet.snapshots.<manager_id>`。
- 值存储为 JSON 数组（最新快照在前），**上限保留最近 5 份快照**，超出自动淘汰最旧记录，避免配置表无限膨胀。
- 单条快照结构：

```json
{
  "snapshot_id": "pd-a1b2c3d4e5f6",
  "created_at": "2026-12-15T12:00:00+00:00",
  "manager_id": "manager-ops",
  "previous_system_prompt": "...",
  "previous_playbooks": [
    {
      "playbook_id": "pb-...",
      "slug": "existing-slug",
      "title": "...",
      "trigger_keywords": ["..."],
      "sop_markdown": "...",
      "required_tools": [],
      "stakes_level": "medium",
      "enabled": true
    }
  ],
  "before_chars": 3200,
  "after_soul_chars": 620,
  "playbook_count": 3
}
```

### 3.2 事务一致性与幂等性

- **`apply_prompt_diet(..., dry_run=True)`**：
  - 默认 `dry_run=True`，严格零写入；
  - 支持接收用户在前端微调后的 `soul_prompt` 与 `playbooks` 覆盖项（校验长度上限、`normalize_slug`、唯一性与合法 `stakes_level`）；
  - 当 `dry_run=False` 时，在单一 PostgreSQL 事务内先获取 `lock_managers` 与目标 Manager 行锁，读取并加 `FOR UPDATE` 锁定快照设置行：
    - 若目标 `soul_prompt` 与现有值相同且所有 Playbook 均为 `unchanged`，则视为幂等空操作（不写冗余快照、不无谓递增版本号）；
    - 否则先持久化新快照（截断至最新 5 条），再原子更新 `managers.system_prompt` 并 upsert 发生变更的 Playbooks；
  - 事务提交后再调用 `fleet.apply(manager_id)` 同步运行态常驻进程。
- **`rollback_prompt_diet(manager_id, snapshot_id)`**：
  - 在单一事务内加锁，按 `snapshot_id` 定位快照（不存在返回 404）；
  - 将 `managers.system_prompt` 精确恢复为 `previous_system_prompt`；
  - 将该 Manager 下的 `manager_playbooks` 精确对齐回 `previous_playbooks`（删除快照之后新增的 Playbooks，恢复被修改或被删除的 Playbooks）；
  - 事务提交后刷新 `fleet.apply(manager_id)`。

---

## 4. V1 API 契约（`looper/agents/v1_domains/prompt_diet.py`）

全部接口均为 `operator_only=True`、`level=ActionLevel.INSIDE`，写接口均纳入 `mobile_auth._READ_ONLY_DENIED_OPS`：

| Operation ID | Route | Risk | 说明 |
| --- | --- | --- | --- |
| `prompt_diet.preview` | `POST /api/v1/prompt_diet/preview` | `read` | 确定性预览瘦身方案、字符/Token 节省量、候选 SOUL 与 Playbooks，零写入 |
| `prompt_diet.apply` | `POST /api/v1/prompt_diet/apply` | `write` | 执行拆解（默认 `dry_run=true`）；支持用户编辑后的 `soul_prompt`/`playbooks` 覆盖，自动保存快照 |
| `prompt_diet.snapshots` | `POST /api/v1/prompt_diet/snapshots` | `read` | 列出指定 Manager 最近最多 5 份瘦身回滚快照摘要 |
| `prompt_diet.rollback` | `POST /api/v1/prompt_diet/rollback` | `write` | 按 `snapshot_id` 原子还原 `system_prompt` 与 Playbooks 至拆解前状态 |

错误处理：

- 不存在或已软删除的 `manager_id`、不存在的 `snapshot_id` → `404 not_found`；
- 非法的 `max_soul_chars`、空 `soul_prompt`、非法或重复 `slug`、非法 `stakes_level` → `400 invalid`。

---

## 5. 前端交互向导（`web/src/components/prompt-diet-wizard.tsx`）

挂载于 Settings → Managers 的每个 `ManagerRow` 内（当该 Manager 具有非空 `system_prompt` 或存在历史回滚快照时展示），完整支持 `useLocale()` 中英双语切换：

1. **当前权重概览**：展示当前 `system_prompt` 字符数与估算每轮 Token 占用，提供可配置的 `max_soul_chars` 输入框（默认 `800`）。
2. **瘦身预览（Preview Diet）**：调用 `prompt_diet.preview`，呈现节省摘要（`Before → After SOUL · -XX% · ~N tokens/turn`）、可在线二次编辑的 SOUL 文本框，以及可展开查看标题、触发关键词与 SOP 正文的 Playbook 卡片列表。
3. **应用拆解（Apply Decomposition）**：将当前（含用户微调的）SOUL 与 Playbooks 通过 `prompt_diet.apply`（`dry_run: false`）原子应用，成功后刷新 Manager 列表与快照列表。
4. **回滚快照（Rollback Snapshots）**：加载 `prompt_diet.snapshots`，展示历史快照时间与前后字符数，支持一键调用 `prompt_diet.rollback` 还原并刷新状态。

---

## 6. 验证计划

1. **后端单测与契约测试**：
   - `tests/test_prompt_diet.py`：覆盖单体 Markdown 拆解（中英混合、代码块内伪标题忽略、无标题大段兜底）、`max_soul_chars` 上限保证、`already_lean` 判定、`dry_run=True` 严格零写入、默认与编辑覆盖 `apply`、连续调用幂等性、快照列表与 5 份上限淘汰、原子 `rollback` 精确恢复原 `system_prompt` 与 Playbooks（含删除新增 Playbook 与恢复旧 Playbook）、无效 `manager_id` / `snapshot_id` 返回 404、OpenAPI 契约与只读移动端拒绝校验；
   - `tests/test_api_v1_document.py`、`tests/test_tool_levels.py`、`tests/test_task_drafts_db.py`、`tests/test_changelog_fragment_check.py`。
2. **前端组件单测与生产构建**：
   - `web/src/components/prompt-diet-wizard.test.tsx`：覆盖空状态隐藏、预览渲染与节省指标、在线编辑 SOUL 后应用、快照展示与一键回滚、中英双语切换；
   - `web/src/components/managers-settings.test.tsx`：验证向导在有 `system_prompt` 的 Manager 行中挂载与联动刷新；
   - `npm --prefix web run build` 全量 TypeScript 与 Vite 构建通过。
