# DSH 0.3.0-rc.4 升级、ACP 默认接入与 Option-A 预热池技术方案（ERD）

- **状态**：实施中（Wave 1A 兼容性升级与标准落盘；Wave 1B ACP/WarmPool 基础设施；Wave 2 `dsh` ACP 默认切流与启动预热）
- **关联规范**：[RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)、[RFC 0002](../../../rfc/0002-acp-first-and-warm-pool.md)
- **前序设计**：[亚秒级 SSE 实时流式推送、进程内 HTTP MCP 与 Option-A 空白预热池 ERD](subsecond-sse-http-mcp-and-warm-pool.zh-CN.md)

## 1. 背景与目标

Looper 当前对 DeepSeek Harness（`@deepseek-ai/dsh`）的版本门禁锁定在 `0.2.2-rc.5`，并通过定制的宿主 Node runner（`runners/dsh/src/sdk.ts`）或单回合 `dsh --profile headless` 驱动会话。随着 `@deepseek-ai/dsh` 演进至 `0.3.0-rc.4`，官方新增原生 `dsh --profile acp`（ACP v1 stdio 协议），具备以下关键优势：

1. **统一 ACP 协议底座**：免去每版本维护深度耦合的内部 Cordis/SDK 私有 API（如 `dsh-tools`、`dsh-system-prompt` 内部结构变动），与 `agy` 等 ACP 运行时共享同一套 `AcpResidentSession`、`WarmAcpPool` 与流式推送管线。
2. **进程内 Streamable HTTP MCP**：`dsh --profile acp` 原生声明 `mcpCapabilities.http: true`，可直接挂载 Looper 进程内 HTTP MCP 端点，消除每会话拉起 stdio MCP 桥接子进程的耗时与进程开销。
3. **亚秒级冷启动与复用**：配合 RFC 0002 Option-A 空白预热池（`WarmAcpPool`）仅预执行 `initialize`、领养 0ms 返回、`session/new` ~33ms 完成；同时为显式选择 `[runtimes] dsh = "runner"` 的部署提供 `RunnerSupervisor.warm("dsh")` 启动预热对等能力。

本方案分两阶段推进：
- **Wave 1A + 1B（基础与兼容）**：先完成 `@deepseek-ai/dsh@0.3.0-rc.4` 全量兼容性修复（`B1`–`B7`）、规范 RFC 0002 落盘、`RunnerSupervisor.warm(kind)` 预热能力，以及 `AcpResidentSession` / `WarmAcpPool` 通用增强（`session/resume`、`session/set_config_option`、`state_dir` 键维度）。
- **Wave 2（默认切流）**：上线 `AcpDshRuntime`，将 `[runtimes] dsh` 默认传输切换至 ACP + `WarmAcpPool`，接入 `looper serve` 启动后台预热，保留 `runner` 与 `cli` 作为显式回退通道，并关闭 RFC 0002 中对应 Known Gap。

## 2. `@deepseek-ai/dsh` `0.2.2-rc.5 → 0.3.0-rc.4` 实测破坏性变更与修复清单

经隔离环境实测验证，`0.3.0-rc.4` 相比 `0.2.2-rc.5` 引入七项直接影响 Looper 的破坏性变更（`B1`–`B7`）：

| 编号 | 变更内容 | 影响路径 | 修复落点 |
| --- | --- | --- | --- |
| **B1** | 依赖 `@deepseek-ai/cordis` 由 `4.1.x` 升级为 `4.2.x`（`4.2.1`），DSH 版本升至 `0.3.0-rc.4` | CLI 探针、SDK runner 版本门禁、SDK composition、插件登记校验、前端安装提示 | `dsh.py`、`dsh_runner.py`、`dsh_sdk_composition.py`、`dsh_plugins.py`、`runners/dsh/src/sdk.ts`（Cordis 正则 `/^4\.2\.\d+$/`）、`web/src/lib/runtime-catalog.ts` |
| **B2** | `@deepseek-ai/dsh-tools` 移除 `ctx.tools.view()`，替换为 `ctx.tools.getAll(scope?) -> readonly ToolDefinition[]` | Headless CLI 启动引导（`no_tools` 注册检查与 MCP 工具集差异校验） | `looper/agents/runtimes/dsh_bootstrap.mjs` 全部三处调用迁移至 `ctx.tools.getAll(...)` |
| **B3** | `@deepseek-ai/dsh-system-prompt` 的 `assemble()` 返回值新增函数属性 `systemUpdates`，导致 `structuredClone()` 抛出 `DataCloneError` | SDK runner 的 `captureConsultDefaults()` 快照 | `runners/dsh/src/sdk.ts` 仅克隆数据字段 `{ sections, contexts, variables, tools }`，并改为首次 fork 时惰性初始化（消除冷启动二次 `runProfile`） |
| **B4** | `@deepseek-ai/dsh-skill-filesystem` 的 `apply(ctx, config)` 新增调用 `ctx.inject(...)` | CLI 技能目录离线校验脚本 `_materialize()` | `looper/agents/runtimes/dsh.py` 内联校验脚本的 mock `ctx` 补充 `inject() {}` |
| **B5** | `headless` 与 `sdk` profile 插件列表重构：`tool-working-directory` 移除（改为 `working-directory-context`）；`tool-office` 更名为 `tool-document`；`tool-executor-native` 替换为 `tool-registry-native`；新增 `upstream-skills`、`cli-account`、`agent-preset-registry`、`deepseek-auth`、`session-data-persisted`、`action-cards`、`creation-recommendations`、`plugin-recommendations`、`cordis-host-runner`、`tool-cordis`、`mcp-manager` | `NO_TOOLS_DISABLED`、runner `disabled`、`RUNNER_DISABLED`、`SDK_ONLY_DISABLED`、`TOOL_PLUGINS_DISABLED`、`dsh_plugins._DISABLED`、固定白名单测试 | 同步更新全部禁用集与白名单测试；`no_tools` 路径保持 `deepseek-auth`、`session-data-persisted`、`tool-registry-native` 启用，禁用 `working-directory-context`、`upstream-skills`、`cli-account`、`agent-preset-registry`、`permission` |
| **B6** | `@deepseek-ai/dsh-tool-fs` 新增 `apply_patch` 工具 | 活动日志与工具摘要展示 | `DshRuntime.tool_summary()` 支持 `apply_patch`（从 `input` 补丁头提取首个目标文件路径） |
| **B7** | Looper 内置 6 个 DSH 插件声明精确引擎版本 `engines.dsh` | `require_plugin_integrity()` 完整性指纹门禁 | 更新 6 个 `dsh_plugins/*/package.json` 的 `engines.dsh` 为 `0.3.0-rc.4`，使用 `plugin_fingerprint()` 重算并更新 `LOOPER_PLUGINS_FINGERPRINT` |

## 3. `dsh --profile acp` 协议能力与架构设计（Wave 1B / Wave 2）

### 3.1 实测协议能力

对 `dsh --profile acp` 的 `initialize` 响应实测确认以下原生能力：

- `mcpCapabilities.http: true`：支持在 `session/new` / `session/resume` 中直接挂载 Streamable HTTP MCP 服务端，无需每会话拉起 stdio 桥接进程。
- `sessionCapabilities: { close: {}, list: {}, resume: {} }`：支持会话恢复（`session/resume`，要求 `cwd` 一致）、列表查询与显式关闭。
- `promptCapabilities: { image: <bool>, audio: false, embeddedContext: false }`：文本与按配置启用的图片输入。
- `session/set_config_option`：支持在会话建立后通过紧凑 JSON 数组格式动态切换会话级配置（如模型、推理档位与模式），与空白预热池解耦进程身份与会话配置的设计天然契合。

### 3.2 权限模式与安全边界

- **隔离主目录与 `--patch`**：每个 DSH ACP 进程使用私有的 `state_dir`（`HOME` / `DSH_HOME` / `XDG_*` 均位于 Looper 托管私有目录），通过 `--patch` 禁用非受控插件（反向通道 `remote-access`/`typert*`、外部技能/子代理/定时任务等），并挂载 Looper 内置 `dsh_plugins/guard` 强制工具白名单、工作目录根路径越界校验与只读策略（`readOnly: true` 仅放行 `read`、`glob`、`grep` 及平台允许工具）。
- **工具挂载**：平台工具（`looper_*`）优先通过进程内 Streamable HTTP MCP（`type: "http"` + Bearer 令牌）注入，不向子进程环境变量暴露平台令牌。
- **`no_tools` 边界保留**：所有 `Launch.no_tools` 角色（`chat_router`、`processor.*`、`leads_check`、`advice_check`、`outbound_check`、`memory_*`、`advisor`）继续走严格单请求审计的 `dsh --profile headless` 路径，经由 `dsh_bootstrap.mjs` 强制零工具、仅允许连接配置端点、单次 `fetch` 审计与输出上限约束，不经由 ACP 工具会话。

### 3.3 计费用量增量回读（JSONL Readback）

ACP 通知流可能不完整携带四桶 token 计费字段（`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_creation_tokens`）。Wave 2 的 `AcpDshRuntime` 在每回合结束后基于会话 `state_dir` 内的 DSH 持久化 JSONL 日志做增量偏移量回读，提取精确的每步 `usage` 记录并上报 `Usage`，保证账单统计与预算软上限口径一致且无重复累计。

## 4. Option-A 预热池与 Runner 预热对等设计

### 4.1 `WarmAcpPool`（ACP 默认路径）

严格遵循 RFC 0002 第 2 节：

1. **进程级键**：`WarmProcessKey(runtime_name, executable, base_argv, account_key, permission_mode, state_dir)`，严格剥离 `cwd`、`prompt_file`、`mcp_servers`、`model`、`effort`。
2. **空白预热**：后台拉起进程仅执行 `initialize` 握手并缓存能力声明，绝不预先调用 `session/new`。
3. **原子领养与 1:1 隔离**：`adopt_initialized(key)` 同步原子弹出一个存活进程（~0ms），归单个 `AcpResidentSession` 独占，随后立即异步触发同键去重补池（失败指数退避、全局 LRU 上限与空闲 TTL 淘汰、`proc_tree.end` 全进程树回收）。
4. **启动非阻塞预热**：`looper serve` HTTP 监听就绪后，从已配置的 `AgentProfile` 动态推导需要预热的 ACP 键并后台预热（零硬编码模型/供应商名，符合 RFC 0001）。

### 4.2 `RunnerSupervisor.warm(kind)`（Runner 显式模式对等）

当运维显式配置 `[runtimes] dsh = "runner"` 时，通过新增的 `RunnerSupervisor.warm(kind: str) -> bool` 在服务启动后后台预热 1 个常驻 runner 成员：

- 持有 `state.lock` 先清理已死亡成员；若已停止、已有存活成员、命中 `state.fatal`、失败次数达到 `MAX_FAILURES` 或正处于重启退避窗口，立即返回 `False`。
- 否则以与 `acquire()` 一致的 `_starts` 登记与取消清理机制执行 `_start(kind, state)` 并返回 `True`；若启动本身抛 `RunnerUnavailable`，记录告警并返回 `False`（不抛未捕获异常）。
- 与并发 `acquire()` 通过 `state.lock` 串行协同，避免重复拉起第二个进程；空闲回收逻辑 `_stop_idle` 仅在存活成员数 `> 1` 时回收，因此预热好的单个成员天然常驻保活。

## 5. 发布、升级与回退策略

1. **版本协同升级**：DSH 探测与运行路径强制精确版本匹配 `0.3.0-rc.4`（配合 Node 22.19+ 与 `@deepseek-ai/cordis` 4.2.x）。使用 DSH 的部署在升级本版本 Looper 时需同步执行 `npm install -g @deepseek-ai/dsh@0.3.0-rc.4`；未使用 DSH 的部署不受影响，无数据库迁移。
2. **渐进式切流**：
   - Wave 1A（本 PR）：完成 `0.3.0-rc.4` 全量兼容升级、RFC 0002 落盘与 `RunnerSupervisor.warm(kind)`；既有默认 `[runtimes] dsh = "runner"` 与 `"cli"` 行为无缝升级。
   - Wave 1B：增强 `AcpResidentSession` 与 `WarmAcpPool`（`session/resume`、`session/set_config_option`、`state_dir` 键）。
   - Wave 2：合入 `AcpDshRuntime` 与启动预热接线，默认切流至 `[runtimes] dsh = "acp"`；运维可随时通过 `[runtimes] dsh = "runner"` 或 `"cli"` 无损回退。
3. **回退路径**：若需回退至 `0.2.2-rc.5`，需同步回退 Looper 版本并执行 `npm install -g @deepseek-ai/dsh@0.2.2-rc.5`。

## 6. 验收与可观测标准

- **单元与门禁测试**：全部非 DB 的 `test_dsh*`、`test_runner*`、`test_pi_dsh*`、`test_profile_registry*`、`test_asyncio_wait_for_ratchet.py`、`test_async_file_io_ratchet.py`、`test_changelog_*` 全绿；新增 `RunnerSupervisor.warm` 单元测试覆盖预热成功、幂等跳过、并发 `acquire` 去重、停止/致命错误/退避拒绝与取消回收。
- **真实隔离安装包验证**：在隔离的 `@deepseek-ai/dsh@0.3.0-rc.4` 环境下运行全部 `LOOPER_TEST_INSTALLED_DSH=1 tests/test_dsh_*_installed.py` 与 `tests/test_dsh_runner.py`，确认 0 失败、插件白名单与模型可见工具集精确受控、无外网泄漏、无未激活插件告警。
- **可观测指标（Wave 2 切流验收）**：`warm_pool.hits / misses / primed / evicted / in_flight` 完整上报；热领养 `<10ms`、热 `session/new` `<100ms`；全量流式事件（`thinking_delta`、`assistant_delta`、`tool_start`、`tool_end`、`steer`）端到端亚秒级可见。
