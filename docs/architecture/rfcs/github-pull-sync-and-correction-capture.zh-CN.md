# NAT 友好型 GitHub Pull 同步与确定性人工纠偏自动捕获（Wave 9-D）

> 状态：Implemented
> 目标：在不依赖公网 Webhook 暴露的前提下，提供基于增量游标的只读 GitHub Issue/PR Pull 同步管道；同时提供 100% 确定性、零 LLM 调用（遵循 RFC 0001）的人工纠偏自动捕获管道，对瞬态任务令牌与敏感凭据进行清洗，强制附加可追溯出处，仅以 `PENDING` 提案落盘并联动 Rule of Three 重复纠偏检测。

---

## 1. 背景与目标

在个人开发机、内网办公环境或 NAT 后的自托管部署场景中，Looper 实例通常无法直接暴露公网 HTTPS 端口接收 GitHub Webhook 推送；此外，运维或开发者在日常协作中频繁给出纠偏反馈，若依赖人工整理沉淀，往往流于口头，若直接把原始反馈写入长期 Playbook 或知识库，又存在两大风险：

1. **瞬态污染（Volatile Token Pollution）**：原始反馈中常夹杂具体 PR/MR 编号、Git Commit SHA、ISO-8601 时间戳、本机绝对路径，甚至误粘贴的 Token/API Key。直接沉淀会导致长期规则迅速腐化或泄露凭据。
2. **静默越权变更**：未经人工 Diff 审核即自动修改 Playbook 或知识库，违背 Looper 的 Diff-Gated Self-Learning 原则。

Wave 9-D 引入两个零模型依赖的确定性模块解决上述问题：

- `looper/agents/github_pull_sync.py`：面向 NAT 环境的只读增量 GitHub 拉取同步器，复用 `system_settings` 持久化游标，并将事件统一注入 `inbound_bus.process_inbound_event`；
- `looper/agents/correction_capture.py`：确定性人工纠偏捕获器，执行瞬态令牌/凭据清洗、有效纠偏过滤、出处标注、`PENDING` 提案落盘，并触发 `rule_of_three.detect_rule_of_three` 检测重复模式。

---

## 2. 方案设计

### 2.1 NAT 友好型 GitHub 增量游标同步（`looper/agents/github_pull_sync.py`）

无需公网 Webhook，仅需本机已认证的只读 `gh api`（或测试注入的自定义 `fetcher`）按游标拉取增量更新：

1. **仓库名强校验（`validate_github_repo`）**：
   - 严格匹配 `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`，同时拒绝 `.` 与 `..` 路径段，杜绝命令/URL 路径注入。
2. **游标存储键（`cursor_setting_key`）**：
   - 复用 `system_settings` 表，键名固定为 `github_pull_sync.cursor.<owner>/<name>`。
   - 首次同步游标缺失时优雅降级为 `since=None`。
3. **只读拉取器（`_fetch_github_issues_via_gh`）**：
   - 通过 `subprocess.run` 调用 `gh api --method GET repos/<owner>/<name>/issues?...`，固定传入 `stdin=subprocess.DEVNULL` 与 `timeout=15.0`，严禁任何写操作。
   - 异步外层使用 `asyncio.timeout(...)`（禁用 `asyncio.wait_for`）配合 `asyncio.to_thread(...)` 避免阻塞事件循环。
   - 有 `since` 游标时按 `sort=updated&direction=asc` 顺序增量拉取，避免高活跃仓库跳过较早更新；无游标时按 `direction=desc` 拉取最近更新窗口。
4. **规范事件映射（`issue_item_to_inbound_event`）**：
   - 通过 `"pull_request" in item and item["pull_request"] is not None` 区分 `pull_request` 与 `issue`。
   - 构造 `inbound_bus.InboundEvent`：
     - `source_kind = SourceKind.GITHUB`
     - `entity_kind = "pull_request" | "issue"`
     - `entity_ref = "<owner>/<name>#<number>"`
     - `subject_key = "github:<owner>/<name>#<number>"`（与现有 `EntityWatch` 对齐）
     - `dedupe_key = "github:<owner>/<name>#<number>:<revision>"`（基于 `(system, entity_id, revision)` 实现跨轮询与重放幂等去重）
     - `author_id` 与 `is_bot`（识别 `user.type == "Bot"` 或 `[bot]` 后缀）
     - `payload_summary` 记录 `source_system="github"`、`revision`、`summary`、`state`、`sync_mode="pull"` 等结构化摘要。
5. **安全水位推进（`sync_github_repo_events`）**：
   - 逐条调用 `inbound_bus.process_inbound_event`，完整保留防自环、原子幂等去重、Bot 白名单过滤、人工接管暂停与单调权限上限交集。
   - **仅当拉取与入站处理全部成功**时，才将 `system_settings` 中的游标推进至本批观测到的最新 `updated_at`（按解析后的 UTC 时间戳比较，避免 `Z` 与 `+00:00` 字符串比较偏差）；若本批为空或拉取异常，不推进游标，防止本地时钟偏移漏抓事件。

### 2.2 确定性人工纠偏自动捕获（`looper/agents/correction_capture.py`）

1. **瞬态令牌与凭据清洗（`sanitize_correction_lesson`）**：
   按严格优先级执行确定性正则替换，防止短期任务上下文或凭据污染长期知识：
   - **凭据脱敏优先**：`Bearer <token>`、`gh[pousr]_<token>`、`github_pat_<token>`、`sk-<token>` 统一替换为 `[REDACTED]`；
   - **ISO-8601 时间戳**：匹配 `YYYY-MM-DDTHH:MM...` 替换为 `<timestamp>`；
   - **本机绝对路径**：匹配 macOS/Linux 常见本机目录前缀（用户主目录、临时目录、系统临时目录）替换为 `<path>`；
   - **PR/MR/Issue 编号**：匹配 `#<digits>` 与 `!<digits>` 替换为 `#<id>`；
   - **Git Commit SHA**：匹配显式 `commit <7-40位hex>` 以及同时包含数字和十六进制字母的 7–40 位 hex 令牌，替换为 `<sha>`（避免误伤纯英文词或纯数字）；
   - **空白规范化**：合并连续空白字符并裁剪首尾。
2. **可行动性门禁（`is_actionable_correction`）**：
   - 拒绝空文本、常见无实质信息确认词（如 `ok`、`lgtm`、`retry`、`继续`、`重试` 等，忽略大小写与末尾标点），以及去除空白后不足 12 个字符的碎片输入；
   - 非可行动反馈直接返回 `{"captured": False, "reason": "non_actionable", ...}`，不写入数据库。
3. **强制出处标注与只读草案落盘（`capture_human_correction`）**：
   - 每条捕获的纠偏强制附加 `[source:<source_id>; date:<YYYY-MM-DD>]`；
   - 通过 `learning_flywheel` 工厂函数（支持 `playbook` / `knowledge_note` / `routing_rule`）生成带 unified diff 与 `base_sha256` 的 **`PENDING`** `LearningProposal`，并经 `looper.db.inbound_bus_and_learning.create_learning_proposal` 持久化；
   - **硬不变量**：本模块永不自动审批、永不直接修改 `manager_playbooks` 或知识库内容。
4. **Rule of Three 重复模式检测**：
   - 落盘后读取该 `manager_id` 的近期提案列表，交由 `rule_of_three.detect_rule_of_three` 聚合分析；当同类纠偏累计达到阈值（默认 `>= 3`）时，在返回值 `rule_of_three` 中输出 `recommendation="promote_to_deterministic_rule"` 候选供运维升级为确定性规则。

---

## 3. 安全边界与异常兜底

- **零 LLM 调用**：两个模块均为纯确定性逻辑，不包含任何模型或供应商名称（遵循 RFC 0001）。
- **只读拉取与超时隔离**：GitHub Pull 同步仅执行 `GET` 请求，`stdin=DEVNULL`，子进程与异步调用均有显式超时（使用 `asyncio.timeout`），故障时保留旧游标等待下次重试。
- **失败不推进游标**：若 `fetcher` 抛出异常或某条事件入站失败，游标不会被提前写入，确保至少一次投递并依赖 `inbound_bus` 的 `dedupe_key` 保证幂等。
- **单向审批门禁**：人工纠偏捕获只能产出 `status="pending"` 的提案，所有实际生效必须经过现有 Diff 审批与 `base_sha256` 漂移校验。
- **公开仓库安全**：清洗器与测试用例均不嵌入真实本机路径、内部系统标识或个人凭据。

---

## 4. 验收与测试覆盖

单元测试位于 `tests/test_correction_capture_and_github_sync.py`，覆盖：

1. **GitHub Pull 同步**：
   - 仓库名合法性与非法输入拒绝（空串、缺失斜杠、路径穿越、注入字符）；
   - `cursor_setting_key` 命名规范；
   - PR 与 Issue 项准确映射为规范 `InboundEvent`（含 `entity_kind`、`entity_ref`、`subject_key`、`dedupe_key`、Bot 识别）；
   - 游标首次缺失降级、增量推进、多条乱序取最新 `updated_at`、空结果与异常时不误推进游标；
   - 经 `inbound_bus.process_inbound_event` 实现重复同步幂等去重与 Bot 过滤。
2. **人工纠偏自动捕获**：
   - 各类瞬态令牌与凭据清洗（`#<id>`、`!<id>`、7–40 位 Commit SHA、ISO-8601 时间戳、本地路径、Bearer/GitHub/API Key）；
   - 无意义反馈（空串、`ok`、`lgtm`、`retry`、`继续`、`重试`、过短文本）被拒绝且不落库；
   - 强制 `[source:<id>; date:<YYYY-MM-DD>]` 出处格式；
   - 仅创建 `status="pending"` 提案，不自动审批或修改目标 Playbook；
   - 累计 `>= 3` 条匹配纠偏后准确触发 `rule_of_three` 升级建议。
