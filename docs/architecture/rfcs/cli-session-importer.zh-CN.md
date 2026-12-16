# 本机多 CLI 会话导入（Import Session）技术方案（ERD）

## 1. 背景与 Paseo 竞品调研

开发者日常会在终端直接使用 Claude Code、Codex CLI、Antigravity CLI（`agy`）、Pi 或 Grok 进行临时排查与探索，往往聊到一半才希望将该会话接管进 Looper 工作台——在桌面端/移动端继续查看完整上下文、搜索归档、或直接从对话派生后台任务。

通过对开源编排器 Paseo（`getpaseo/paseo`：`import-session-sheet.tsx`、`import-session-list.web.tsx`、`agent-sdk-types.ts`、`providers/claude/transcript-history.ts`、`providers/codex/thread-history.ts`）源码的深度调研，总结其核心体验优势与两处局限：

| 维度 | Paseo 的优秀设计 | Paseo 的局限 | Looper 改进方案 |
| --- | --- | --- | --- |
| 跨 CLI 发现 | 统一 `listImportableSessions` 展示标题、首尾提示词预览、`cwd`、分支与活跃时间 | 依赖运行中的 provider / daemon 列表，且大量临时目录会话容易污染列表 | 纯本地只读扫描 `claude-code` / `codex` / `agy` / `pi` / `grok`；按目录名预过滤临时/测试目录，按 `st_mtime` 预排序后仅读首尾 `64 KiB`，3,000+ 目录 `< 50 ms` |
| 目录失效处理 | 支持按当前工作区或全局筛选 | 原工作树/目录被删除后报 `"Working directory does not exist"` 拒绝导入 | 将完整对话落库 PostgreSQL `chat_messages` 并生成结构化 `pending_handoff`（标注原目录已清理），**目录删除后仍可无损导入、检索并跨模型续聊** |
| 续聊与去重 | 已导入会话去重，一键导入即切入会话 | 强绑定原 CLI 进程与单 provider 续聊 | 支持幂等去重（已导入一键「打开」或可选「再次导入」），并通过 `manager_sessions.pending_handoff` 让任意已配置 Agent Profile / 账号池无缝接棒续聊 |

## 2. 方案对比与选型

- **方案 A（仅透传原生 `--resume <external_id>`）**：优点是同 CLI 同目录零上下文重构；缺点是无法跨 Runtime/跨账号池续聊（例如把终端 Claude Code 会话导入后用 `agy` / `codex` 管家续聊）、原目录删除即彻底失败、且无法在 Looper 历史界面立即展示完整过往消息。
- **方案 B（推荐：历史转录落库 + 结构化 `pending_handoff` 跨运行时续聊 + 来源去重）**：
  1. 扫描器以 `asyncio.to_thread` 只读解析各 CLI 本机 JSONL 转录，提取干净的用户/助手对话与紧凑工具调用摘要（过滤系统提示词注入、`<environment_context>`、sidechain 子链及内部心跳唤醒消息）。
  2. 导入时原子创建命名 `operator_sessions` 会话、按原时间戳批量写入 `chat_messages`（工作台即刻可浏览/检索完整历史），并在 `manager_sessions` 写入带正确 `context_policy_version` 的结构化 `pending_handoff` 简报（包含来源 CLI、原目录及存在状态、Git 分支、首轮目标与最近 6 轮核心上下文）。
  3. 在 `system_settings["chat.imported_sessions"]` 记录 `<provider>:<external_id> -> thread_id` 映射（上限 500 条），实现列表去重与幂等导入。
  4. 零新增模型调用，完全遵循 RFC 0001；续聊走用户当前配置的 `manager` Agent Profile。

## 3. 接口与数据结构

### 3.1 `POST /api/v1/session_import/list`（`operator_only=True`，`risk="read"`，`ActionLevel.INSIDE`）
- **入参**：`providers?`（字符串数组）、`project_id?`、`cwd?`、`query?`、`include_ephemeral?`（默认 `false`）、`limit?`（`1..200`，默认 `50`）。
- **出参**：
  - `sessions`: `ImportableSession[]`，含 `provider`、`external_id`、`title`、`first_prompt_preview`、`last_prompt_preview`、`cwd`、`cwd_exists`、`git_branch`、`matched_project_id`、`matched_project_name`、`estimated_messages`、`last_activity_at`、`file_size_bytes`、`imported_session_id`。
  - `provider_counts`: 各 CLI 可导入计数映射。

### 3.2 `POST /api/v1/session_import/import_session`（`operator_only=True`，`risk="write"`，`ActionLevel.INSIDE`）
- **入参**：`provider`（枚举 `claude-code` / `codex` / `agy` / `pi` / `grok`）、`external_id`、`manager?`（默认 `"manager"`）、`title?`、`profile_id?`、`force_new?`（默认 `false`）。
- **出参**：`{ session_id, manager, title, imported_count, already_imported, cwd, cwd_exists }`。

## 4. 安全与性能边界

- **严禁路径穿越 / 任意文件读取**：客户端绝不传递任意文件路径；仅接受白名单 `provider` 与严格正则校验的 `external_id`（`^[A-Za-z0-9._:-]{4,128}$`），服务端仅在受信任的本机 CLI 根目录（`~/.claude/projects`、`~/.codex/sessions`、`~/.codex/archived_sessions`、`~/.gemini/antigravity-cli/brain`、`~/.pi/agent/sessions`、`~/.grok/sessions`）内解析目标文件，并做 `resolve().is_relative_to(root)` 校验。
- **异步无阻塞与有界内存**：全部文件扫描与解析运行在 `asyncio.to_thread`；列表扫描仅读首尾各 `64 KiB`；全量导入逐行流式读取，单行上限 `2 MiB`、最多保留最近 `200` 条对话消息、单条内容上限 `24,000` 字符、`pending_handoff` 上限 `6,000` 字符。

## 5. 前端交互入口

- **工作台左侧「会话」栏**：紧邻搜索与 `+`（新建会话）按钮新增极简图标按钮「导入本机会话」，点击弹出 `ImportSessionDialog`（支持搜索、全部目录/当前项目切换、Provider 过滤标签、显示临时目录开关、已导入一键「打开」与一键「导入并切换」）。
- **全局命令面板（`⌘K`）**：新增动作项「导入本机 CLI 会话 / Import Local CLI Session」，任意页面一键直达工作台并打开导入弹窗。

## 6. 验收标准

- 后端单测（`tests/test_session_importer.py`）：覆盖 5 类 CLI 真实 JSONL 格式解析、临时目录过滤、原目录已删除的容错导入、路径穿越拒绝、`session_import.list` / `import_session` 幂等去重与 `context_policy_version` 对齐。
- 前端单测（`web/src/components/import-session-dialog.test.tsx`）：覆盖列表加载、Provider 过滤、搜索、打开已导入会话及导入后跳转。
- 策略与门禁：`test_client_policy.py`、`test_tool_levels.py`、`test_v1_domain_discovery.py`、`test_api_v1_document.py`、`test_task_drafts_db.py`、`test_async_file_io_ratchet.py`、`test_web_source_boundary.py` 及 `web build` 全绿。
