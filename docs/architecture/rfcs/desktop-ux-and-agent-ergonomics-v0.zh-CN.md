# RFC：对标 Orca 源码的 Looper 架构优势对比与能力补充方案（v0）

- **状态：** Phase E1–E5 核心能力均已落地并交付对应细化 ERD（见 `provider-account-pool-v0.zh-CN.md`、`orca-interaction-ux-v1.zh-CN.md`、`phase-e2-webhooks-and-attention-v0.zh-CN.md`、`phase-e3-engine-resilience-and-rework-resume-v0.zh-CN.md`、`phase-e4-computer-use-and-mobile-hysteresis-v0.zh-CN.md`、`phase-e5-workspace-hooks-and-remote-env-v0.zh-CN.md`）
- **相关：**
  - [总体架构文档](../agent-system.md)（三层编排、Managed Browser Mode A、Mode C Desktop Service、HTTP API）
  - [产品与界面设计](../../design.md)（`web/` 信息密度与克制交互规范）
  - [多模式接入与可选轻量 Relay RFC](looper-remote-access-v0.zh-CN.md)（直连优先与零配置 Docker Relay）
  - [多运行时架构 RFC](multi-runtime-agents-v0.zh-CN.md) & [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)

---

## 1. 定位边界与既有壁垒（哪些必须坚持，绝不照搬）

通过逐模块对照 Looper 与桌面级 Agent 工作站（ADE，以开源项目 Orca 为代表）的源码实现，双方形成了高度互补的定位分化：
- **Looper 的核心定位**：7×24 常驻数字员工后端与多端编排引擎（强治理、可持久化、多渠道异步触达）；
- **Orca 的核心定位**：面向开发者的桌面端多 Agent 交互工作站（强白盒可视化、多账号与配额韧性、即兴编排与动手验证工具链）。

### 1.1 Looper 已经显著领先、必须坚决保留的核心壁垒
1. **三层强约束质量闭环**：`Manager → Planner（协议校验/动态 Replan）→ Worker + 强制独立 Reviewer + ReviewPanel + AcceptanceGate`，非松散提示词约定。
2. **PostgreSQL 强一致事务与运行账本**：`FOR NO KEY UPDATE SKIP LOCKED` 并发调度、结构化 `step_attempts`/`task_outcomes`（Wilson 95% CI）、每轮增量花费与 `prompt_layers` 溯源（优于单机分散 SQLite）。
3. **`AgentRoom` 代码级防游说边界**：硬拦截 Worker 游说 Reviewer、`ping_pong` 熔断、接口变更广播。
4. **双层 Worktree 与确定性合并**：`task_workspaces` + `step_workspaces` 内存三路合并与零污染失败回滚。
5. **治理与多端触达**：Cost Guard 双口径预算熔断、全局消息路由（R0–R3）、飞书/Telegram 持久化流式渠道、`obs-srv` 人工门禁长期记忆、原生 SwiftUI iOS 客户端 + 直连优先与零配置自托管 Docker Relay、以及 Mode C 跨进程排他租约与浏览器三向隔离。

### 1.2 明确不照搬的设计（避免偏离定位）
1. **不照搬重型桌面 IDE 壳体**：不做递归多面板自由分屏、全量 Monaco 编辑器、内置 Jupyter Notebook 或视觉皮肤插件市场，保持 `web/` 克制紧凑与多端响应式体验。
2. **不照搬自由交互 PTY 终端接管绕过状态机**：保持结构化事件流与审计闭环，不让自由终端旁路门禁与成本核算。
3. **不照搬本地第三方工具历史扫描与桌面伴侣小部件**：以 PostgreSQL 与 `obs-srv` 为事实源，不扫描宿主机 25+ 外部 IDE 私有目录。
4. **不照搬自动覆写 `MEMORY.md`**：坚持 Looper 现有带 `content_hash`、风险标签与人工确认门禁的记忆写入链路（仅可借鉴“代码自动记录只读月度完成流水 + 请求者归属标注”作为只读补充）。

---

## 2. Orca 相对 Looper 的 8 大真实优势与源码级差距矩阵

| 优先级 | 能力领域 | Orca 源码级长处 | Looper 当前源码缺口 | 补充价值 |
| --- | --- | --- | --- | --- |
| **P0-1** | **多账号凭证池、实时额度监控与限流自动切换** | Claude（`CLAUDE_CONFIG_DIR`）/ Codex（`CODEX_HOME`）/ OpenCode（XDG）实现进程级多账号并行隔离；Antigravity（`agy`）用加密 Vault + 切前保存旧 token + CAS 写回 + Launch Restore 防覆写，并用 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 无切号探活 inactive 账号；统一 `ProviderRateLimits` 监控 `5h`/`weekly`/`buckets`/`extraUsage`，撞限按配额组（`gemini`/`3p`）批量防惊群自动切号（≤3 跳） | OAuth 运行时均绑定宿主机单一登录态；`agy_usage.py` 硬编码单版本 `"1.5.29"` 在 `1.5.30+` 失效且未过滤 `disabled` 桶；`agy.py` 仅软链 legacy token、依赖全局 Keychain 导致老进程刷新覆写新号；`admission.py` 冷却粒度在逻辑 Provider 级，无同 Provider 账号池轮转 | **极高**：直接根治 `agy` 切号需 `killall` 的覆写竞态与单号撞 429 停摆问题，保障数字员工 7×24 不断档 |
| **P0-2** | **通用 Webhook 接入 + 主体折叠 + 预检降本 + 工单连接器** | 声明式 `where/pick/subjectFrom` Webhook 过滤与同主体折叠（防告警/PR 风暴重复起任务）+ 持久化账本恢复；Automation 支持轻量 Shell `precheck` 过滤无事不唤 LLM；Linear（一次拉全 Issue+子任务+评论+媒体）/ Jira（Markdown↔ADF 双向无损转换）原生工单闭环 | 已有 `looper/relay/` 公网 HTTPS 入口但尚无通用 `/api/webhooks/<id>` 触发与 `subjectFrom` 折叠；定时任务缺少无 LLM 预检门；缺少统一 Issue Tracker（Linear/Jira/GitHub Issues）双向接单与回写能力 | **极高**：把 Looper 从“被动聊天应答”升级为“事件驱动 + 工单闭环的自主数字员工” |
| **P0-3** | **Web 工作台白盒评审与关注度体验** | 单页虚拟化聚合 Diff + 拖拽多行行内 Note 一键发给运行中 Agent；全工作区划词 `Add to Chat`（带防隐形 Prompt Injection 净化）；全局 `Cmd+J` 跨会话全文搜索（标识符切分+纠错）；底部单点 `Attention Pill` + 严格拒噪策略（过滤 `coordinator-only`/`bot-spawned` 噪音，当前视口自动消红点）；验收产物抽屉预览与语音输入 | `work-changes.tsx` 仅列文件路径不展示 Diff，看改动需切 IDE；`WorkSwitcher` 仅限 Work 页且无正文全文检索；`WorkAttention` 仅在管家宽屏右栏可见，切页失去全局感知；无划词引用与语音入口 | **高**：不破坏克制布局前提下补齐「看 Diff → 提意见 → Agent 改代码」闭环与全局掌控感 |
| **P1-1** | **单机引擎韧性、会话续做与电源感知** | 严守 `unverifiable ≠ exited`（区分 `stop_unknown` / `abandoned` 围栏止损）；Worker 返工三级续用链（`steer` → `resume_session` 复上下文 → `fresh worker` 附摘要）+ Turn-Only `--interrupt`；`awakeClock` 仅计清醒时间 + Dark Wake 守卫防合盖误超时；Daemon 零间隙原子 `rename` Socket + 子进程增速熔断（防 fork 炸弹） | `WorkerPool` 返工偏重开新进程重读代码库；`scheduler.py` / `worker.py` 按墙钟判超时在合盖休眠时易误杀；`keeper` 缺少原子 Socket 替换与子进程风暴熔断 | **高**：显著降低返工 Token 消耗与长任务假超时/失控风险 |
| **P1-2** | **动手验证工具链跃升（Mode A + Mode C + Mobile Emulator）** | Browser 动作后走「导航收敛 + DOM-quiet + 保留 `[ref=eN]` 的 `snapshot --delta`」与门禁受控 Cookie 导入；macOS Computer Use 基于 `CGEventSetWindowLocation + field 51 + postToPid` 实现真·后台不抢焦点输入 + `StableElementIndexes` 树 Diff + `TextInsertionReadback` 落盘校验 + 危险快捷键拦截；内置 iOS Simulator / Android ADB 模拟器操控 | Mode A 每次返回整页快照（≤20K）消耗高且缺少按域名受控导入登录态；Mode C 对非标准控件/Electron 仍需退回前台抢焦点；完全缺少移动端模拟器操控工具，无法自动验改后的 iOS App | **中高**：大幅压降验证 Token 成本，打通 Web + 桌面无打扰 + 移动端全端自动验收 |
| **P1-3** | **移动端链路切换滞回防抖与托管中继安全演进** | `MobileEndpointHysteresis` 滞回状态机（常规 ≥10s 连续 3 次直连探活成功且快于 Relay 才静默升级回直连，回落 Relay 后 60s dwell 防边缘 Wi-Fi 震荡）；公共中继走应用层 E2EE v2（X25519 + HKDF + 防降级锁） | `ConnectionManager.swift` 支持 Wi-Fi 直连优先与 5G 跳过 LAN，但缺少 Relay 在线时后台静默升级回直连的滞回防抖；`looper-relay/v1` 面向自托管假设 Caddy 终结 TLS（若未来托管公共中继需补应用层 E2EE） | **中**：提升移动弱网/切网丝滑度，并为公共中继演进预留安全路线 |
| **P2-1** | **弹性环境抽象与联邦远端执行面** | `EnvironmentProviderDriver` + `ShellRecipeDriver`（`create/suspend/resume/destroy` + Write-ahead 防云 VM 泄漏 + 恢复完整性校验）；`--on <server>` 跨机派单与带序列号可靠中继 | `task_containers.py` 仅被动治理 Worker 起的 Compose 容器，无主动弹性环境供给；Worker 全部跑在 `looper serve` 单机 | **中**：面向重编译、跨 OS 与云 DevBox 扩容 |
| **P2-2** | **能力清单指纹授权与日历/邮件增量触发** | 插件/扩展按「能力集 + 内容哈希」绑定授权指纹（更新字节即重审）+ `onError: 'deny'` 钩子；Google Workspace 1 分钟增量 History 轮询驱动免公网回调的邮件/日程自动化 | 已有 `dsh-plugins` 登记与确认流，尚未泛化为统一能力指纹治理；缺少原生邮件/日历主动触发器 | **中**：扩展数字员工“秘书/运营”场景与安全生态 |

---

## 3. 核心能力补充方案设计（Phase E1 – E5）

### 3.1 Phase E1（P0-1）：多账号凭证池、实时额度监控与限流自动切池

#### 核心突破：Looper 对 `agy` 可实现比 Orca 更彻底的「文件级物理隔离多账号池」
- Orca 因需与用户交互终端共享宿主机唯一 Keychain 登录，被迫维护沉重的全局单槽位状态机；
- Looper 本身是无交互终端依赖的后台编排器，且已对每次运行隔离 `--gemini-dir`。借助 `agy >= 1.5.16` 支持的 **`AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`**（已在 `agy 1.5.30` 存在，编码前做一次 30 秒本机黑盒实测确认其配合真实 `HOME` 不触碰 macOS Keychain），可实现：
  1. **本地隔离目录（`0700` / 文件 `0600`）**：`<runtime_root>/.local/accounts/<vendor>/<account_id>/`
     - **`agy`**：存放 `antigravity-oauth-token`（或 `1.5.30+` 的 `antigravity-oauth-token-unified` + `antigravity-oauth-token-unified-session`）及 `installation_id`。启动 `agy acp` 时注入 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`、`AGY_CLI_DISABLE_AUTO_UPDATE=true` 并清洗冲突 env；将账号槽位文件**复制**（严禁 symlink，防原地 truncate+write 撕裂）进本次 run 的 `<gemini-dir>/antigravity-cli/`；结束时仅当 `refresh_token` 与 `auth_method` 一致且过期时间更新时 **CAS 原子回写**到账号槽位。结果：**彻底物理杜绝老 `agy` 覆盖新号、免 `killall agy`、不污染宿主全局登录、支持多 `agy` 账号真正并行**。
     - **`claude_code`**：每账号独立 `<account_id>/home/`，启动注入 `CLAUDE_CONFIG_DIR`（保留现有 `--setting-sources ""` 密封）。
     - **`codex` / `grok`**：保留现有私有 `CODEX_HOME`/`GROK_HOME` 与 `linked_login`，但源目标改为该账号专属 `auth.json`。
  2. **PostgreSQL 数据模型（增量迁移）**：
     - `provider_accounts`（`id`, `provider_id`, `label`, `email`, `subject_hash`, `auth_slot` (`dir`/`legacy`/`unified`), `storage_relpath`, `status`, `priority`, `last_authenticated_at`, `signed_out_at`）；
     - `provider_account_cooldowns`（PK `(account_id, quota_group)`，`blocked_until`, `reason`, `source_record_id`）；
     - 扩展 `provider_limit_windows` 增加 `account_id`、`bucket_group`、`extra_usage JSONB`（主键升级为 `(provider_id, account_id, window_name)`）。
  3. **实时额度采集升级**：
     - 修复 `looper/agents/runtimes/agy_usage.py`：移除 `"1.5.29"` 单版本硬编码，改为 `>= 1.5.22` semver 校验（保留零 turn 安全检查、`disabled: true` 桶过滤与 `1.5.30` unified 槽位支持）；
     - 新增后台低频轮询器（默认 15min + 429 触发按需刷新 + 1.5s 错峰）：Agy 使用临时 `HOME` + `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 无侵入探活并 CAS 回写 token；Claude 直调 `/api/oauth/usage`；Codex 按 `CODEX_HOME` 加锁调 `codex app-server`。
  4. **两层切号与防惊群故障转移**：
     - **池内切号（位于 `admission.py` 之前）**：按 `(provider_id, model)` 映射 `quota_group`（Agy 区分 `gemini`/`3p`/`all`；Claude 区分 `fable`/`default`）；遇 429 或 `login_required` 按 `(provider_id, account_id, quota_group)` 串行防惊群写入冷却/失效，池内自动切下一个健康账号重试（最多 3 跳 `MAX_ACCOUNT_HOPS`）；对常驻 Manager/Planner 会话自动回收旧进程并以新账号重启恢复（`session/load` 失败则自动降级摘要交接）；
     - **跨 Profile 降级**：仅当池内全部账号不可用时，才触发 `admission.py` 逻辑 Provider `FROZEN` 与既有 `fallback_profile_id` 降级。
     - 向后兼容：`provider_accounts` 为空时 100% 沿用现有宿主机单账号登录行为。

---

### 3.2 Phase E2（P0-2 & P0-3）：事件/工单驱动接入 + Web 工作台白盒评审升级

#### A. 通用 Webhook 与研发工单闭环（后端）
1. **原生 Webhook 网关（复用 `looper/relay/` 公网入口，无需另建云服务）**：
   - 新增 `/api/webhooks/<hook_id>`（HMAC 签名校验 + 持久化接收账本 + 断电恢复）；
   - 引入声明式规则契约：**`where`**（最多 8 条件白名单运算符，防原型污染/DoS）、**`pick`**（白名单摘取字段控 Token）、**`subjectFrom`**（同 PR / 同告警 ID 的后续事件自动折叠进活跃任务或去重，防告警风暴）。
2. **定时任务无 LLM Precheck**：
   - 扩展 `scheduled_tasks` 支持可选轻量 `precheck_command`（带超时与进程树强杀），返回非零/无变化时跳过拉起 Agent，大幅降本。
3. **统一 Issue Tracker 连接器（Linear / Jira / GitHub Issues）**：
   - 抽象只读聚合上下文（一次拉全 Issue + 子任务 + 评论 + 关联关系 + 受控图片附件）与带确认门禁的写回能力（Jira 内置 Markdown ↔ ADF 转换器），支持 Manager 接单、拆任务与自动同步进度/PR 链接。

#### B. Web 工作台克制跃升（`web/`，严格遵守 `docs/design.md`）
1. **`WorkChanges` 轻量内联 Diff + 行内 Review Note 回传**：
   - 扩展 `web/src/components/work-changes.tsx`，在抽屉/展开层提供轻量 Unified/Split Diff 预览（不引入重型 Monaco）；
   - 支持点击行号或拖拽行区间添加 Review Note，汇集后一键格式化注入当前 Task/Planner 对话草稿（先确认再发或直发），形成完整评审闭环。
2. **全局 `Cmd/Ctrl+K` 跨会话全文搜索**：
   - 将 `WorkSwitcher` 升级至 `App.tsx` 全局层，后端基于 PostgreSQL FTS / `pg_trgm` 统一索引任务标题/结果、管家对话正文、记忆条目与报错摘要。
3. **全局单点 Attention 胶囊 + 消噪契约**：
   - 在顶栏/侧栏固定收敛一个单点高优先级胶囊（为 0 时隐藏），点击弹出 `WorkAttention` 分组列表一步直达；
   - 引入分层过滤策略：子 Worker 常规完成不抢人类注意力，仅待决策/审批/失败项亮起，当前视口已阅读项自动消未读。
4. **划词「引用到对话」+ 验收产物原位预览 + 可选语音输入**：
   - 选中报告/Diff/日志文本浮出「引用到对话」，经隐形字符净化后以 Markdown `>` 追加进草稿框；
   - `acceptance_artifacts` 图片/Markdown 报告支持原位抽屉预览，Composer 尾部增加克制的可选麦克风按钮（Web Speech / 可配 STT）。

---

### 3.3 Phase E3（P1-1）：单机执行韧性与续做原语加固

1. **Worker 返工三级上下文复用链 + Turn-Only Interrupt**：
   - Reviewer 打回或需求变更时，按优先级走 **`mid-turn steer`（运行中）→ `resume_session`（续用原 Worker 上下文省 Token）→ `fresh worker`（带前序摘要兜底）**；
   - 统一 Turn-Only Interrupt 原语（支持时仅中断当前轮次并投递新指令，不支持时在回执中显式降级为排队消息）。
2. **严格围栏止损（`unverifiable ≠ exited`）**：
   - `WorkerPool` 与 `keeper` 明确区分 `stopped`、`stop_unknown`、`abandoned`，存活不明时禁止直接重派双写同一分支。
3. **唤醒感知时钟（Awake-Only Clock）与宿主自保**：
   - `scheduler.py` 与 `worker.py` 超时判定剔除宿主机睡眠跳变时间，避免 Mac 合盖休眠误杀任务；
   - `keeper/server.py` 升级为私有临时路径 + 存活探测 + 单次 `rename` 零间隙原子发布；在 `proc_tree` 层引入子进程增速熔断器防 fork 炸弹。

---

### 3.4 Phase E4（P1-2 & P1-3）：动手验证工具链跃升与移动端防抖

1. **Mode A Managed Browser 升级**：引入动作后 `ActionEffects`（导航收敛 + DOM-quiet）+ 保留 `[ref=eN]` 的 `snapshot --delta`；复用 Confirmation Gate 支持按域名受控导入登录 Cookie。
2. **Mode C Desktop Service 升级**：在 `macos_ax_helper.swift` 引入可选的后台无打扰事件投递（`field 51 + CGEventSetWindowLocation + postToPid`）、`StableElementIndexes` + AX 树 Diff、`TextInsertionReadback` 输入落盘回读校验、危险快捷键拦截表（`Cmd+Q`/锁屏）与锁屏快速失败探测。
3. **新增可选 Mobile Emulator 能力**：沿用 Mode C 租约与审计安全模型，一期落地 macOS `xcrun simctl` + Simulator AX 树 + 截屏驱动，闭环 `mobile/ios/` 自动化验证。
4. **iOS `ConnectionManager` 滞回防抖**：在 Relay 在线状态下增加低频后台直连探测与滞回门槛（如连续多次探测达标才静默切回直连、回落 Relay 后设冷却 dwell），消除边缘 Wi-Fi 反复抖动。

---

### 3.5 Phase E5（P2）：弹性环境供给、轻量化联邦节点与生态扩展

1. **`EnvironmentProviderDriver` 抽象 + `ShellRecipeDriver`**：在 `task_workspaces.py` 之上支持 `looper-env.yaml` 声明式拉起/挂起/恢复/销毁容器、SSH 或云 DevBox，完整引入 Write-ahead 防泄漏与 Resume 完整性校验。
2. **中心控制面 + 轻量化远端执行节点（`looper-node`）**：保持 PostgreSQL、Manager、Planner、Reviewer 裁决与 Cost Guard 集中在中心 `looper serve`，复用 `looper/relay/` WS 多路复用 + `keeper/` 将 Worker/Step 算力联邦派发至远端节点（带能力协商、幂等 `attempt_id` 与序列号确认）。
3. **连接器与治理补齐**：邮件/日历 1 分钟增量轮询触发器；长尾 SaaS 统一交 MCP / Composio；将「能力清单 + 内容哈希绑定授权指纹」与 `onError: 'deny'` 泛化到未来工具/插件接入。

---

## 4. 建议推进路线图

| 阶段 | 建议交付顺序 | 预期收益 |
| --- | --- | --- |
| **Phase E1** | **先验 `agy 1.5.30` 文件隔离 → 落地多账号凭证池 + 修复 `agy_usage.py` + 429 自动切池** | 立刻解决日常最高频卡点（切号覆盖与撞额度中断），为 7×24 数字员工扫清最大稳定性障碍 |
| **Phase E2** | **通用 Webhook（含 `subjectFrom` 折叠）+ Shell Precheck + Web 工作台内联 Diff/评论回传 + 全局 `Cmd+K` 与 Attention 胶囊** | 同时补齐“外部事件自主驱动”与“桌面评审最后一公里”两大核心体感 |
| **Phase E3** | **Worker 返工上下文续用 + Turn-Only Interrupt + Awake-Only Clock + `keeper` 原子发布/防 fork 炸弹** | 显著省 Token、消合盖误超时、加固长任务可靠性 |
| **Phase E4** | **Mode A 增量快照 + Mode C 后台无打扰输入 + 轻量 iOS Simulator 驱动 + iOS 链路滞回防抖** | 全端（Web/桌面/移动端）自动化验收与移动弱网体验闭环 |
| **Phase E5** | **弹性环境 Recipe + `looper-node` 跨机派单 + 邮件/日历触发器** | 面向多机算力扩容与通用数字员工秘书场景演进 |
