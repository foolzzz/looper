# RFC：对标桌面级 Agent 工作站的 Looper 演进规划——多账号凭证池、白盒工作台与轻量动态组队（v0）

- **状态：** 规划中（架构差距盘点与分期演进路线图；各子能力编码前需单独细化 ERD 并确认）
- **相关：**
  - [总体架构文档](../agent-system.md)（三层编排、Managed Browser Mode A、Mode C Desktop Service、HTTP API）
  - [产品与界面设计](../../design.md)（`web/` 视觉与信息密度规范）
  - [多模式接入与可选轻量 Relay RFC](looper-remote-access-v0.zh-CN.md)（直连优先与零配置 Docker Relay）
  - [多运行时架构 RFC](multi-runtime-agents-v0.zh-CN.md) & [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)

---

## 1. 背景与定位边界

Looper 当前已具备较完备的 **7×24 常驻数字员工后端引擎** 能力：
- **异构运行时已覆盖 10+ 种**：`claude_code`、`codex`、`agy`、`grok`、`cursor_agent`、`coco`、`pi`、`dsh`、`omp`、`ttadk`、`acp` 与 API Runtime，支持按角色选模型；
- **重治理持久化编排**：全局消息路由（R0–R3）、多领域数字员工 Manager、PostgreSQL 任务/验收/完成账本、Cost Guard 预算熔断、User Gate 人工审批、Seatbelt/Bubblewrap 沙箱隔离与 `CONTROL_PLANE` 无中断热升级；
- **多端远程触达与桌面/浏览器工具**：飞书/Telegram/Web 工作台、原生 SwiftUI iOS App（直连优先 + 零配置可选 Docker Relay + APNs 推送）、Managed Browser（Mode A）与无打扰后台桌面控制（Mode C Desktop Service）。

但在**桌面交互体验、多账号韧性、即兴轻量编排与端到端移动端验收**上，对标以 **Orca（`stablyai/orca`）** 为代表的新一代桌面级 Agent Development Environment（ADE），Looper 存在若干高价值体验与工程短板。本 RFC 系统梳理这些真实差距，给出可落地的补齐设计与分期研发路线，使 Looper 在保持「7×24 常驻数字员工」核心护城河的同时，吸纳桌面 ADE 的交互流畅度与编排灵活性。

---

## 2. 差距全景对比（Looper 现状 vs 桌面 ADE 标杆）

| 优先级 | 能力领域 | 桌面 ADE（以 Orca 为例）的长处 | Looper 现状缺口 | 补齐目标 |
| --- | --- | --- | --- | --- |
| **P0-1** | **多账号凭证池、额度监控与限流自动切换** | 原生管理多套 Provider 账号（`claude`/`codex`/`opencode`/`devin`/`antigravity`），实时展示 5h/周配额，撞限自动切号；对共享全局槽位的 `agy` 实现加密 Vault + 切号回存旧 token + CAS 写回 + 启动前漂移检测恢复 | 所有运行时绑定宿主机单一登录态；无多账号配额仪表盘；单号 429 需手工切号；`agy` 存在老常驻进程刷新 token 覆写新登录态的竞态 | 落地 **Provider Account Pool**：`claude`/`codex` 按账号隔离配置目录；`agy` 优先探索 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` + `--gemini-dir` 文件级物理隔离（彻底杜绝老进程覆写、支持并行多号），不可隔离环境降级为加密 Vault + CAS + 原子回收常驻进程 |
| **P0-2** | **白盒交互工作台与一键人工接管** | Worktree 树 + 活跃 Agent 终端/聊天平铺可见，关联 PR/Issue Reference，人类随时点进实时流打字接管或交接，支持跨会话全文检索 | `Work` 工作台偏任务卡片与阶段摘要，后台 Worker/Reviewer 执行偏黑盒；缺少实时分屏观察、一键暂停接管/交还、Worktree 拓扑视图与跨会话全文搜索 | 在 `web/` 补齐 **Workspace/Worktree 拓扑视图**、**Live Agent 白盒实时流分屏**、**Takeover 一键接管/交还** 与 **跨会话全文检索** |
| **P1-1** | **轻量即兴动态组队 + 邮箱唤醒 + 围栏止损** | 无需预配固定分层，任意对话 Agent 可临时拉起异构子 Worker、结束回合休眠等待 Mailbox 唤醒（零轮询），支持原地续聊复用已有分支 Worker、`send --interrupt` 打断纠偏与严格的 `exited`/`lost` 围栏止损（Fencing） | 现有 Manager → Planner → Worker/Reviewer 三层流水线偏重治理，面对轻量探索性/临时多 Agent 协作显得流程偏重，且缺少“对已结束分支 Worker 发消息原地唤醒”和统一邮箱唤醒原语 | 在核心执行层补充轻量 **Ad-hoc Team & Mailbox 原语**（`run / dispatch / ask / reply / send --interrupt / fence`），支持轻任务即兴组队、原地续聊与严谨围栏止损 |
| **P1-2** | **内置移动端模拟器验收工具（Mobile Emulator）** | 内置 `orca-emulator`（iOS Simulator & Android ADB）无障碍树、点击/手势/输入与实时画面，闭环移动端开发测试 | 已有 Mode A 浏览器与 Mode C 桌面 AX 服务，但尚无受控的 iOS Simulator / Android Emulator 交互与截屏工具 | 沿用 Mode C 安全租约/审计模型，新增可选 **Mobile Emulator** 能力（先落 macOS `simctl` + Simulator AX/截屏，后扩 Android `adb`） |
| **P2-1** | **按工作区弹性环境与跨机远端 Worker 派发** | Per-Workspace Environment Recipes（按需唤醒/休眠容器、VM、云沙箱、SSH 主机）与 `--on <server>` 跨机派单回收 | Worker 仅在当前宿主机本机执行，重编译、跨 OS（macOS ↔ Linux）或强隔离一次性沙箱需手工处理 | 支持项目级 **Environment Recipe** 声明，并复用 SSH / `looper-relay/v1` 支持将指定步骤派发至远端配对 Looper 节点 |
| **P2-2** | **Agent-First 自发现与工作台轻插件** | `agent-context` 机器可读 Schema + 版本严格同步的内置 Skill + React/TSX 面板与事件 Worker 插件生态 | 已有 `loopercli` 和 `looper-skill`，但缺少面向 Agent 的紧凑能力 Schema 与前端自定义面板扩展点 | 提供 `looper agent-context` 与 Skill 版本漂移检查；为 `web/` 预留受控只读/事件驱动的 **Workbench Panel Extension API** |

---

## 3. 核心补齐方案设计

### 3.1 P0-1：Provider 多账号凭证池与限流自动切换（最高收益）

#### 设计要点
1. **分运行时采用最彻底的隔离策略**：
   - **`claude_code` / `codex`**：在 `<runtime_root>/accounts/<provider>/<account_id>/`（`0700`）维护独立配置目录，启动子进程时注入对应 `CLAUDE_CONFIG_DIR` / `CODEX_HOME`，实现**真并行多账号**与零干扰；
   - **`agy`（Antigravity）双策略设计**：
     - **策略 A（首选，待 5 秒本机实测确认）**：启动 `agy acp` 时注入 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`，并将每个账号的 OAuth token 独立存放在该账号专属的 `0600` 文件、软链进当次运行的 `--gemini-dir/antigravity-cli/antigravity-oauth-token`，**彻底绕过 macOS 全局 Login Keychain**。结果：物理杜绝老进程刷新 token 覆盖新号、支持多 Manager/Worker 并行跑不同 `agy` 账号、不污染宿主日常终端登录；
     - **策略 B（兜底，若特定平台或版本不支持纯文件隔离）**：借鉴 Orca 的 `native-account-service` 机制——加密 Vault 存快照 + 切换前先回存当前槽位最新 token + CAS 预期指纹写回 + **由 Looper 先优雅回收所有受管常驻 `agy acp` 进程再切号并 `session/load` 自动恢复**（把人工 `killall agy` 彻底自动化）。
2. **统一配额观测与熔断路由**：
   - 后台低频采集每个账号的 `5h` / `weekly` 剩余额度与冷却截止时间（`retry_after`），在 Dashboard **Settings → Provider Accounts** 与顶栏状态条集中展示；
   - 调度层按策略（`priority` / `least_used`）选号；当某账号命中确认 429 / 配额耗尽时，标记冷却并自动切池重试，**对常驻 Manager 会话自动回收旧进程并以新账号 `session/load` 无感续聊**。
3. **安全边界**：
   - 凭证文件强制 `0600`，严禁进入 PG 明文、日志、API 响应或导出包；`accounts.*` 写操作全部 `operator_only`（`read_only` 移动设备与子 Agent 一律 `403`）。

---

### 3.2 P0-2：白盒交互工作台、Worktree 拓扑与一键人工接管

#### 设计要点（严格遵循 `docs/design.md` 视觉与信息密度规范）
1. **Workspace / Worktree 拓扑视图**：
   - 在 `Work` 工作台提供可切换的 **Worktree 视图**：按仓库分组列出所有活跃任务与步骤的 Git Worktree、分支名、未提交变更计数、关联 PR/MR/Issue 链接（`references`）与活跃 Agent 进程状态，支持一键清理已合入 Worktree。
2. **Live Agent 白盒分屏面板（实时可观测 + 随时接管）**：
   - 点击任意运行中 Manager / Worker / Reviewer，可展开实时结构化流（工具调用、命令输出、思考摘要、耗时与 Token 消耗），宽屏支持 2 栏并排观察多 Worker 进度；
   - 提供 **Takeover（人工接管）** 动作：
     - **轻量纠偏（Steer）**：直接复用现有 mid-turn steering 往运行中会话插队发指令；
     - **暂停接管（Pause & Takeover）**：优雅暂停当前步骤推进、暴露交互输入/本地 Worktree 路径让操作者亲自修改或执行命令，完成后点击「交还 Agent 续跑」，自动带着最新 git diff 恢复执行。
3. **跨会话全文检索（Cross-Session Search）**：
   - 利用现有 PostgreSQL `tsvector` / trigram 索引，在工作台顶部提供 `Cmd+K` 全局搜索，一键检索历史 Manager 对话、Task 决策快照、Worker 输出摘要与报错信息。

---

### 3.3 P1-1：轻量即兴动态组队（Ad-hoc Team）+ 邮箱唤醒 + 围栏止损

#### 设计要点
1. **定位互补**：不替代现有三层重治理流水线，而是作为 Manager / 复杂任务内的**轻量协作原语**，解决“临时拉 2～4 个异构 Agent 并行干活、中间需要互相问答、干完即散”的场景。
2. **核心原语（`/api/v1/orchestration/*` + 内部工具）**：
   - `dispatch_start(agent, model, worktree_mode=current|new_child|existing, spec)`：按需拉起异构子 Worker；若目标分支已有完成但未释放的 Worker，优先复用上下文原地续聊；
   - `mailbox`（`ask` / `reply` / `send --interrupt` / `worker_done`）：事件驱动休眠-唤醒——主控派发完即结束回合释放算力，子 Worker 提问或完工时由服务端自动唤醒主控投递消息；
   - **严格 Fencing（围栏止损）**：将 Worker 异常明确拆分为 `exited`（进程已确认退出）与 `lost` / `unverifiable`（存活不明）；对 `unverifiable` 禁止直接重试，必须先执行 `fence_stop`（撤销其写权限/令牌或终止进程组）或 `fence_abandon`（标记隔离并开新分支）后才允许重派，防止并发写脏同一分支。

---

### 3.4 P1-2：内置 Mobile Emulator 验收工具

- 复用 [Mode C Desktop Service](../agent-system.md#mode-c-desktop-service) 的安全底座（默认关闭、显式租约、仅限授权任务、敏感输入脱敏、全量审计）；
- 第一阶段聚焦 macOS **iOS Simulator**：封装 `simctl` 生命周期 + Simulator 无障碍树读取 + 点击/滑动/输入/深链（`openurl`）+ 实时截屏，直接赋能 Looper 自身及用户移动端项目的无人值守 UI 回归验证；
- 第二阶段扩展 Android `adb` 模拟器与真机调试。

---

### 3.5 P2-1 & P2-2：弹性环境、跨机派单与轻插件扩展

- **Environment Recipes**：允许仓库或项目配置声明 `local` / `container` / `ssh` / `cloud-devbox` 运行时配方，按任务生命周期自动拉起与闲置休眠；
- **跨机 Worker 派发**：复用 `looper-relay/v1` 或配对 SSH 宿主机，让主控 Looper 将指定步骤路由到远端高配节点（如 Linux 编译机或 GPU 机）执行并回收产物；
- **Agent-First 自发现与工作台扩展**：新增 `looper agent-context --json` 输出紧凑能力清单与 Skill 版本一致性校验；在 `web/` 预留声明式只读/事件订阅面板扩展接口，允许按团队定制专属监控或编排视图。

---

## 4. 建议研发实施顺序

| 阶段 | 范围 | 为什么先做 | 前置依赖 |
| --- | --- | --- | --- |
| **Phase E1（P0-1）** | **多账号凭证池 + 额度监控 + 限流自动切号（含 `agy` 文件隔离验证）** | 直接解决日常高频卡点（撞额度中断、手工 `killall agy` 防覆写），对 7×24 数字员工稳定性提升立竿见影 | 本机 5 秒实测 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 隔离行为 + 单独 ERD |
| **Phase E2（P0-2）** | **白盒工作台升级（Worktree 拓扑 + Live Agent 分屏 + 一键接管 + 跨会话全文搜索）** | 最大幅缩小与桌面 ADE 的体感交互差距，让重治理后台引擎同样具备“所见即所得”的掌控感 | 无（基于现有 SSE 与 PG 索引直接演进） |
| **Phase E3（P1-1）** | **轻量即兴动态组队 + Mailbox 唤醒 + Fencing 止损** | 补齐“轻任务即兴组队”与“重任务三层流水线”之间的空白，释放 10+ 异构运行时组合威力 | 可与 E2 并行 |
| **Phase E4（P1-2）** | **受控 Mobile Emulator 验收工具（先 iOS Simulator）** | 补全 Web（Mode A）+ 桌面（Mode C）+ 移动端的全端闭环验收 | 复用 Mode C 安全租约底座 |
| **Phase E5（P2）** | **弹性环境 Recipe、跨机派单与工作台轻插件** | 面向多机扩容与团队自定义工作流演进 | 复用已合入的 `looper/relay/` |
