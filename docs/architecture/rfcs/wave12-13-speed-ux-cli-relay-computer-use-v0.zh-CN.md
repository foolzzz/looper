# ERD：Wave 12–13 极致响应速度、全站 UX 减法、CLI 双向接力、双模 Computer Use 与 iOS 模拟器验收

- **状态：** 设计已确认，分 4 条零重叠文件边界工程轨并行实施
- **基线：** `v2.15.87`（`f858fe58f`）
- **发布节奏：** 节奏 A（功能 PR 过门禁即合入 `main` 并热升本机服务，波次收尾集中切 `v2.15.88` Release tag 与桌面客户端包；发版等 CI 期间开发不停）

---

## 1. 背景与目标

`v2.15.87` 已完成多模型脑暴圆桌、唯一数字员工整合、多账号 OAuth 池（含 >97% 配额守卫）、本机 5 大 CLI 会话单向导入、Super Quick Ask、故障台账、一/二级导航解耦以及 iOS 17 项连接与协议加固。下一阶段聚焦五个直接决定日常生产力体感的纵深缺口：

1. **首字响应延迟（TTFT）**：新建会话或冷启动常驻 ACP 进程仍需现场完成子进程拉起、`initialize`、`session/new` 与模型设置握手，体感慢于轻量桌面客户端；
2. **CLI 与工作台双栖割裂 & 文件轻编辑范围受限**：当前仅支持将本机 CLI 会话静态导入一次，无法增量同步上游新对话或一键在终端/内置 `xterm.js` 中续接；Web 端 `WorkFileExplorer` 仅在 Task 视图可用且缺少行号、脏状态保护与保存前 Diff 预览；
3. **信息过载与故障噪音**：左侧一级侧栏仍平铺 22 个 Settings 项；未被任何活跃角色引用的 `warn` 自检项（如闲置运行时登录态）仍会打开活跃故障计数；`#employee` 页面的待确认学习提案深埋子 Tab，且审批 Watch 前缺少显式指纹防漂移校验；
4. **Computer Use 引擎未与日常工作台闭环**：后端已具备 Mode A/B（受控 Playwright + Cookie 导入）与 Mode C（macOS Accessibility/ScreenCaptureKit 桌面操控），但 `browser-settings.tsx` 全英文且配置门槛高，`#work` 右侧分屏缺少实时截图流与内联审批入口；
5. **iOS 仅靠本地模拟器验证缺少自动化闭环**：在无外发签名期间，本机 iOS 端通过 iOS Simulator 连接 `http://127.0.0.1:8767`，亟需一套 `Mode M` 无头模拟器自动配对/巡检/截图验收脚本，并补齐原生语音输入体验。

---

## 2. 模块一：常驻会话预热池与首字提速（Warm Standby Pool）

### 2.1 架构与数据结构
- 新增 `looper/agents/runtimes/warm_pool.py` 提供进程内有界 `WarmAcpPool`：
  - **键设计**：`spec_fingerprint = sha256(canonical_json(argv, cwd, env_digest, mcp_servers_digest, model, read_only, auto_approve_all))`，严格遵循 RFC 0001（只消费已配置 Profile 的 `AcpResidentSpec`，不硬编码任何模型名）。
  - **容量与生命周期**：每个 `spec_fingerprint` 最多预热 **1** 个空闲已握手进程（已完成 `initialize` + `session/new` + 可选 `session/set_model`），全局 LRU 上限 **2** 个空闲进程，空闲 TTL `600s` 自动回收。
  - **健康与失效**：领用前检查 `proc.returncode is None` 且 `stdin` 未关闭；服务关停、配置变更或账号池切号时调用 `close_all()` / `invalidate()`，经 `proc_tree.end` 干净释放子进程树。
- **异步安全**：所有超时统一使用 `asyncio.timeout(...)`（禁止 `asyncio.wait_for`），后台补货任务带异常收敛与指数退避（失败不打崩主链路）。

### 2.2 核心流程
1. 新建无历史 `saved_session_id` 的常驻 ACP 会话（如 `AcpResidentSession` / `agy_channel`）启动首轮时调用 `warm_pool.acquire(spec)`；
2. **命中**：`<10ms` 直接接管已握手进程进入 `session/prompt`，并异步触发后台补货 1 个同指纹预热进程；
3. **未命中**：按既有路径冷启动，首轮完成后后台异步预热下一个空闲槽；
4. **即时阶段回执**：在派发 `session/prompt` 瞬间立即推送轻量阶段事件，前端乐观气泡立刻显示阶段进展（`连接中 → 思考中 → 执行工具`），消除首字等待期的空白假死感。

### 2.3 验收与监控
- 单测 `tests/test_warm_acp_pool.py` 覆盖：命中 `<50ms` 无重复拉起、指纹不匹配回落、死进程驱逐、TTL 过期回收、后台补货与 `close_all()` 清理；通过 `test_asyncio_wait_for_ratchet.py` 与 `test_async_file_io_ratchet.py`。

---

## 3. 模块二：Paseo 进阶 CLI 双向接力 & 项目/任务 `⌘S` 轻量代码编辑器

### 3.1 CLI 双向接力 API 契约（`/api/v1/session_import/*`，全部 `operator_only=True`）
1. **`POST /api/v1/session_import/get_session_link`**（`risk="read"`, `ActionLevel.INSIDE`）
   - 入参：`{ "session_id": str }`
   - 逻辑：反查 `system_settings["chat.imported_sessions"]` 溯源记录；若命中则通过 `asyncio.to_thread` 轻量扫描对应本地 CLI 转录当前消息总数，计算 `has_upstream_updates = upstream_total_count > imported_count` 并组装原生续接命令。
   - 返回：`{ linked, provider, provider_label, external_id, cwd, cwd_exists, imported_count, upstream_total_count, has_upstream_updates, resume_command }`
2. **`POST /api/v1/session_import/sync_session`**（`risk="write"`, `ActionLevel.INSIDE`）
   - 入参：`{ "session_id": str }`
   - 逻辑：仅读取本地转录中索引 `>= imported_count` 的新增消息，批量追加至 `chat_messages`（`operator_key(session_id).text`），同步刷新 `manager_sessions.pending_handoff` 增量摘要并更新溯源计数（幂等去重，不重复写入旧轮次）。
   - 返回：`{ session_id, appended_count, total_count }`
3. **`POST /api/v1/session_import/prepare_cli_handoff`**（`risk="write"`, `ActionLevel.MACHINE`）
   - 入参：`{ "session_id": str, "provider": "claude-code"|"codex"|"agy"|"pi"|"grok", "cwd"?: str, "project_id"?: str }`
   - 逻辑：适用于**任意** Looper 会话（无论是本机导入还是 Looper 原生新建）。读取最近 40 条对话，使用 `file_io` 在 `<runtime_root>/.local/cli-handoffs/<safe_session_id>.md` 落盘受限交接简报（拒绝路径穿越与软链逃逸）。
   - 命令生成：若原会话源自同一 provider 且 `cwd_exists`，优先输出原生恢复命令（`claude --resume <id>`、`codex resume <id>`、`agy --conversation=<id>`、`grok --continue`、`pi --continue`）并附增量交接提示；跨 CLI 或 Looper 原生会话输出目标 CLI 启动命令与引用交接文件的首句提示词。
   - 返回：`{ provider, cwd, cwd_exists, command, handoff_path, handoff_prompt, is_native_resume }`

### 3.2 项目级受控文件浏览与 `⌘S` 编辑器升级
- 新增 `looper/agents/v1_domains/project_files.py`（注册于 `tests/operation_levels.json`，`ActionLevel.MACHINE`, `operator_only=True`）：
  - `POST /api/v1/projects/files_list` / `file_read` / `file_write`
  - 复用 `looper/agents/task_files.py` 的 `dir_fd` + `O_NOFOLLOW` 路径隔离、敏感文件拦截、1 MiB 上限与 `expected_sha256` 乐观锁（并发冲突返回 HTTP `409 conflict`）。
- 前端 `WorkFileExplorer` 升级：
  - 同时支持 `taskId` 与 `projectId` 双上下文（并在项目详情页挂载工作区文件编辑器）；
  - 编辑器补齐：同步行号槽、`Tab` / `Shift+Tab` 两空格缩进、已打开标签页未保存脏点 `●` 与切换/关闭未保存确认、保存前内联 **Diff 对比视图**、以及保存后一键 **「引用已保存改动到对话（`@path`）」**。
- 前端 `<CliSessionRelayBar />`：在工作台会话顶栏展示来源徽章、`↻ 同步新消息` 按钮（支持导入弹窗与会话顶栏双入口）以及 `在终端 CLI 续接` 弹层（切换目标 CLI、一键复制命令/提示词或交由桌面终端打开）。

---

## 4. 模块三：Settings 22→5 侧栏收敛、故障降噪与数字员工学习/指纹门禁

1. **一级侧栏 Settings 22→5 分组收敛（`sidebar.tsx` + `settings.tsx`）**
   - 左侧导航 `SettingsGroup` 不再平铺 22 个子页面，改为渲染 `SETTINGS_GROUPS` 的 **5 个清晰分组**（`模型与供应商` / `角色与编排` / `对话与渠道` / `知识与治理` / `系统与接入`），点击进入分组主页并在 `SettingsPage` 顶部保留二级子页切换栏；
   - 在 `SettingsPage` 顶部新增**即时设置搜索框**，支持按中英文名称与描述实时过滤全部 22 项并一键跳转。
2. **未引用 Profile 咨询类告警降噪（`incident_recorder.py`）**
   - 识别 `status == "warn"` 且标记为 `advisory` 或属于「无活跃角色/管家/任务引用该 Profile」（如闲置 TTADK 登录检查）的非可行动告警，不写入/不激活 `system_incidents`，并在下次对账时自动将历史存量同类 `warn` 置为 `resolved`，恢复故障徽标高信噪比。
3. **数字员工学习提案 Diff 审批与防漂移指纹 Gate（`digital-employee-hub.tsx` + `digital-employee-studio.tsx`）**
   - `#employee` 首页顶部在 `pendingProposals > 0` 时展示可折叠 **待确认纠偏学习提案 Diff 横幅**：高亮渲染 `+`/`-` Unified Diff 行、来源溯源与一键 `批准生效` / `驳回`（直连 `/api/v1/learning_proposals/decide`）；
   - EntityWatch 卡片新增 **1-Click 快速接入预设**（GitHub PR Watch / CLI Command Watch）与 `立即巡检`（`/api/v1/digital_employees/watches_poll`）；对 `waiting_gate` 状态执行放行前强制调用 `/api/v1/digital_employees/watches_verify_fingerprint`，遇 `409 fingerprint_drifted` 阻断过期审批并提示上游指纹已漂移需重审。

---

## 5. 模块四：双模 Computer Use 闭环（Mode A/B 浏览器 + Mode C macOS 桌面）

1. **双语配置中心与一键预设（`browser-settings.tsx` + `desktop-approval-banner.tsx`）**
   - 全面接入 `useWorkLocale()` 实现中英双语；
   - 新增 **「一键配置本机 Localhost 视觉验收白名单」**（自动写入 `allowed_hosts: ["localhost", "127.0.0.1"]` + `write_policy: "confirm_each"`），配合受控按域名 Cookie 导入指引；
   - 新增 **macOS Mode C 就绪自检卡片**：读取 `looperDesktop.desktopService.status()` 展示守护进程、`Accessibility` 与 `Screen Recording` 权限灯、系统设置引导与一键启停/紧急熔断按钮。
2. **`#work` 分屏新增「画面实况 / Computer Use」Tab（`work-computer-use-panel.tsx` + `work-split-pane.tsx`）**
   - **懒加载原则**：仅在用户点开 `Computer Use` Tab 时请求 `/api/v1/browser/*`（403/404 静默降级为引导态，不增加全局启动请求、不破坏 `test_gate_pagination_browser.py`）；
   - 聚合展示当前任务/全局受控浏览器与 macOS 桌面会话列表、审计动作时间线（含内联截图缩略图与点击大图预览、URL / App Bundle ID、耗时）、待审批浏览器写确认（绑定 `expected_args_digest`）与 Mode C 应用授权 / 动作确认（绑定 `expected_binding_hash`），以及顶部一键 **紧急停止桌面操控** 按钮。

---

## 6. 模块五：iOS Simulator `Mode M` 回环自动验收与原生语音输入

1. **Simulator-Only 自动配对钩子（`mobile/ios/**`）**
   - 严格限定在 `#if targetEnvironment(simulator)` 编译块内（零真机生产包暴露面），支持通过启动参数 `--looper-sim-server-url`、`--looper-sim-device-id`、`--looper-sim-device-token`、`--looper-sim-initial-tab` 直连本机回环 `http://127.0.0.1:<port>` 并直达目标 Tab（`inbox` / `chat` / `workbench` / `servers`）。
2. **`Mode M` 无头模拟器验收脚本（`scripts/ios/sim_mode_m.py`）**
   - 自动经 `xcrun simctl list devices available -j` 选择可用 iPhone 模拟器、构建 `iphonesimulator` 无签名 `.app`、安装并依次拉起 4 个核心 Tab、采集 PNG 截图与进程存活断言，输出结构化 JSON 验收清单；配套纯逻辑单测 `tests/test_ios_sim_mode_m.py`。
3. **原生 iOS 语音输入（`SpeechDictationController.swift` + `ManagerChatView.swift`）**
   - 基于 `SFSpeechRecognizer` + `AVAudioEngine` 实现按住/点击语音转写输入（在 `project.yml` 声明 `NSMicrophoneUsageDescription` 与 `NSSpeechRecognitionUsageDescription`），在模拟器或未授权环境下给出清晰双语提示而不崩溃。

---

## 7. 验收门禁与风险兜底

- **门禁**：全部 PR 须通过 Python 定向与 Ratchet 测试、Web Vitest + `vite build`、SwiftPM + iOS Simulator/Device 双构建、公开边界零私有词审计、以及**独立只读 UX Evaluator 审计**；
- **兜底**：Warm Pool 任何握手失败透明回落冷启动；CLI 双向接力严格做路径与白名单校验、不修改外部 CLI 原始日志；Computer Use 写动作与 Mode C 操控保持显式指纹绑定与随时一键停止；本机 `:8767` 继续保持 `127.0.0.1:8767` 监听不外曝。
