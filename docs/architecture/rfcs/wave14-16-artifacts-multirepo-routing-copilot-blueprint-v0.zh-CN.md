# ERD：Wave 14–16 实时可交互 Artifacts 画布、多仓联动工作区、难度分级路由与自回归评测、主动副驾与数字员工蓝图

- **状态：** 设计已确认，按 4 槽位滑动窗口流水线接棒 Wave 12–13 滚动实施（OS 沙箱明确暂缓，不在本阶段范围内）
- **基线：** `main`（`9b96f423b`）
- **开发与发版策略：** 节奏 A（功能 PR 过独立 UX 评估与 CI 门禁即合入并热升本机服务，发版等 CI 期间下一波 worktree 不停顿滚动推进）

---

## 1. 背景与总体架构

在 Wave 12–13 打通首字预热池、CLI 双向接力、项目/任务 `⌘S` 编辑器、Settings 22→5 减法收敛、双模 Computer Use 面板与 iOS 模拟器 `Mode M` 之后，Wave 14–16 围绕五大高杠杆能力构建面向高并发多仓工程与数字员工协同的下一代体验：

1. **实时可交互 Artifacts 画布（`W14-A`）**：将结构化 HTML/SVG 原型、Mermaid 架构图、表格与 `.canvas` 节点画布从聊天气泡升格为右侧可缩放、可版本对比、可局部点选批注的一等工作区；
2. **跨仓库多仓联动工作区（`W14-B`）**：打破单项目单 Git 目录限制，支持 `1 主仓 + N 关联仓` 的原子对齐 worktree 编排、跨仓聚合 Diff 与 PR 联动；
3. **难度分级路由、无进展自动 Advisor 会诊与失败转评测飞轮（`W15-A`）**：严格遵循 RFC 0001（仅引用操作者配置的 Agent Profile ID，默认 `off`），按复杂度把轻量查询和复杂重构分流至不同档位 Profile，并在连续卡壳时自动触发只读异构 Advisor 诊断，同时将已批准的纠偏/返工脱敏沉淀为本地回归评测用例；
4. **Quick Ask 2.0 按需前台上下文快抓（`W16-A`）**：`Option+Space` 呼出时按需勾选附带前台应用/窗口标题、剪贴板报错文本或截图（零后台偷录）；
5. **Oncall 30 秒「三诊」战情室、会前 5 分钟上下文简报与数字员工蓝图包（`W16-B`）**：一键拉齐故障/变更/日志生成止损优先三诊卡、关联台账与消息线索生成会前 200 字简报，并支持 `.looper-employee.json` 脱敏蓝图导出、Dry-run 预览导入与导入前自动快照回滚。

---

## 2. 模块一：实时可交互 Artifacts 画布（`W14-A`）

### 2.1 数据模型与识别协议（`web/src/lib/artifacts.ts`）
- **零侵入识别**：解析助手消息中的显式围栏（```` ```artifact title="..." type="html|svg|mermaid|table|canvas" ````）及高置信度结构化围栏（`html`、`svg`、`mermaid`、`canvas`/`json-canvas`、标准多行 `csv`），生成稳定 `artifactKey`（按 `normalize(title) || type` 归并）。
- **版本链**：同一会话内相同 `artifactKey` 的多次输出自动串联为 `v1 → v2 → ... → vN`，支持在画布顶栏切换历史版本与查看 `v(N-1) → vN` 行级 Diff。

### 2.2 渲染与安全隔离（`web/src/components/work-artifacts-canvas.tsx`）
- **HTML / 微原型**：通过 `<iframe sandbox="allow-scripts" srcDoc={...} />` 渲染（**严禁** `allow-same-origin`、**严禁**外联脚本加载，配合内联 CSP `default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:`）。
- **SVG / Mermaid / JSON Canvas**：内建缩放/平移画布与结构化节点视图，点击任意节点或表格行可选中为批注目标。
- **局部点选批注（Point-and-Revise）**：用户输入针对选定区域/节点的修改指令后，发送结构化修订消息 `[Artifact Revision: <title> v<N> | target: <selection>]` 至当前会话或任务（优先 `steer` / 正常发送）。
- **导出**：支持本地文件下载（`.html`/`.svg`/`.mmd`/`.csv`/`.canvas`）以及一键调用 `tasks.file_write` / `projects.file_write` 保存至工作区 `docs/`。

---

## 3. 模块二：跨仓库多仓联动工作区（`W14-B`）

### 3.1 API 契约（`looper/agents/v1_domains/workspace_groups.py`，全部 `operator_only=True`）
- 持久化于 `system_settings["projects.workspace_groups"]`（零破坏性迁移，按 `project_id` 索引）。
- `POST /api/v1/workspace_groups/get`（`risk="read"`, `ActionLevel.INSIDE`）：读取主项目关联的伴随仓库列表 `companion_repos: [{ alias, path, default_branch }]`。
- `POST /api/v1/workspace_groups/set`（`risk="write"`, `ActionLevel.MACHINE`）：校验每个 `path` 为真实本机 Git 仓库（`O_NOFOLLOW` / 无穿越 / `alias` 合法且唯一，最多 8 个伴随仓）并保存。
- `POST /api/v1/workspace_groups/provision_task_worktrees`（`risk="write"`, `ActionLevel.MACHINE`）：以统一分支名 `codex/<task_slug>` 在 `<worktree_base>/<task_slug>/<alias>` 下为组内全部仓库原子创建隔离 worktree；任一仓库创建失败则立即回滚清理已创建的兄弟 worktree 并返回结构化错误。
- `POST /api/v1/workspace_groups/aggregate_status`（`risk="read"`, `ActionLevel.MACHINE`）：并发采集各仓库的分支名、dirty 文件数、ahead/behind 与变更文件摘要。
- `POST /api/v1/workspace_groups/cleanup_task_worktrees`（`risk="write"`, `ActionLevel.MACHINE`）：清理并 `git worktree prune` 该任务在全部仓库下的 worktree。

### 3.2 前端入口
- 在项目页（`web/src/pages/project.tsx`）挂载伴随仓库配置卡；
- 在 `WorkGitPrPanel` 顶部增加 `<WorkMultiRepoBar />` 仓库切换胶囊，支持一眼查看跨仓分支对齐状态、一键建组/清理及切换当前检视仓库。

---

## 4. 模块三：难度分级路由、无进展 Advisor 会诊与失败转评测飞轮（`W15-A`）

### 4.1 RFC 0001 严格合规声明
- 所有路由档位与会诊目标**仅引用操作者已在 `agent_profiles` 中配置的 `profile_id`**，仓库内零硬编码模型名；功能默认 `enabled = false`，开启前不改变任何既有调用路径。

### 4.2 核心模块与 API（`looper/agents/v1_domains/smart_routing_and_eval.py`）
1. **确定性难度分级路由（`looper/agents/smart_routing.py`）**
   - 配置存 `system_settings["routing.smart_tiers"]`：`{ enabled, fast_profile_id, standard_profile_id, deep_profile_id }`；
   - `classify_turn_complexity(text, *, has_stack_trace, file_count, prior_failures, is_readonly_query)` 产出 `{ tier: "fast"|"standard"|"deep", score, reasons, selected_profile_id }`；
   - 接口：`smart_routing.get` / `smart_routing.update` / `smart_routing.preview`（只读预览任意输入会命中哪个档位与 Profile）。
2. **无进展熔断与自动 Advisor 会诊简报（`looper/agents/no_progress_advisor.py`）**
   - 对连续尝试的输出/报错摘要归一化计算 `error_signature` 与 `diff_signature`；当同一签名连续命中 `repeat_threshold`（默认 `2`）或连续空 Diff 达到上限时，触发 `NoProgressTripped` 决策，生成脱敏只读会诊简报供配置的 Advisor Profile 介入破局。
3. **失败样本一键入回归评测飞轮（`looper/agents/eval_flywheel.py`）**
   - 接口：`eval_flywheel.capture`（输入失败任务/纠偏内容与期望断言，经 `redact_diagnostic` 剥离敏感值与绝对路径后写入 `<runtime_root>/.local/eval_flywheel/<case_id>.json`）、`eval_flywheel.list`、`eval_flywheel.run_smoke`（针对已捕获用例运行确定性契约/正则与 Playbook 命中回归校验，返回通过率与退化详情）。

---

## 5. 模块四：Quick Ask 2.0 前台上下文快抓、Oncall 三诊、会前简报与数字员工蓝图（`W16-A` / `W16-B`）

### 5.1 Quick Ask 2.0 按需前台上下文快抓（`W16-A` · `desktop/`）
- **隐私红线**：绝不后台轮询或录制屏幕/剪贴板；仅在用户主动呼出 `Option+Space` 且显式勾选上下文芯片时即时读取一次：
  - `desktop/src/core/context-snap.ts`：采集脱敏结构化快照（前台应用名称与窗口标题、剪贴板纯文本截断摘要（≤4,000 字）或剪贴板图片存在标识），通过 IPC 传给 `quick-ask.html` 展示可逐项取消的预览芯片，发送时格式化为标准上下文围栏。

### 5.2 Oncall 30 秒「三诊」战情卡 & 会前 5 分钟简报（`W16-B` · `looper/agents/warroom_and_brief.py`）
- `digital_employees.generate_warroom`（`POST /api/v1/digital_employees/generate_warroom`, `risk="read"`, `ActionLevel.INSIDE`）：在 30s 有界超时内并发汇总活跃 `system_incidents`、关联活跃 `EntityWatch`、近期失败任务摘要与用户输入症状，输出结构化四段战情卡（`authenticity` 真实性核验、`blast_radius` 影响面评估、`root_cause_hypotheses` Top 假设、`mitigation_draft` 止损/回滚草案）。
- `digital_employees.generate_meeting_brief`（`POST /api/v1/digital_employees/generate_meeting_brief`, `risk="read"`, `ActionLevel.INSIDE`）：按会议主题关键词检索关联任务、活跃 Watch 与近期承诺台账项，输出精炼 200 字会前备忘（待办、关联 PR 状态、未闭环风险）。

### 5.3 数字员工蓝图打包与导入回滚（`W16-B` · `looper/agents/employee_blueprint.py`）
- `digital_employees.blueprint_export`（`risk="read"`, `ActionLevel.INSIDE`）：导出规范 schema `looper-employee-blueprint/v1`（`.looper-employee.json`），包含岗位 `SOUL`/描述、全部启用 Playbooks、L0–L3 Trust Matrix、Watch 模板及 SHA-256 校验和；**严格剥离任何凭证、Token、本地绝对路径与聊天历史**。
- `digital_employees.blueprint_import`（`risk="write"`, `ActionLevel.INSIDE`）：默认 `dry_run=true` 返回将新增/更新的 Playbook 与 Trust Policy 结构化 Diff；执行 `dry_run=false` 前自动把目标数字员工旧状态写入回滚快照（可一键还原）。
- 前端 `#employee`（`digital-employee-studio.tsx`）提供一键导出蓝图、拖拽/粘贴蓝图预览导入、以及 `Oncall 三诊 / 会前简报` 快捷生成入口。

---

## 6. 范围外声明与验收门禁
- **明确不做**：OS 级可视化三档沙箱开关、远端 Devbox 算力调度、Apple Developer 外发 TestFlight 签名。
- **门禁**：所有 PR 须满足文件零重叠边界、零私有文本泄露、RFC 0001、`test_asyncio_wait_for_ratchet.py`、`test_async_file_io_ratchet.py`、`tests/test_gate_pagination_browser.py`、以及 UI 改动必过独立只读 UX Evaluator 评估。
