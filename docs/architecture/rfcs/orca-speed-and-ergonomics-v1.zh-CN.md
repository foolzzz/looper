# ERD: 极致响应速度与交互人体工学专项（10 项全链路提速）

> 版本：Rev 1.0 | 生效基线：`v2.15.90`

## 1. 背景与目标

`v2.15.90` 已完成 ACP 空白预热池、进程内 HTTP MCP、SSE 事件推送与 Manager 热路径优化；在**传输协议、数据库热路径、Git/Worktree 进程开销、前端零白屏切换、流式渲染帧率、终端/快捷键/Diff/Desktop 原生体验**上仍有 10 项显著体感提速空间。

本专项分 4 个严格文件隔离的并行波次（**Speed S1–S4**）落地全部 10 项，目标量化指标：
- HTTP 本地/远程复用连接：`Keep-Alive` 复用率 > 90%，JSON 响应开启 `gzip` 体积下降 >= 60%。
- `tasks.detail` P95 延迟从 22 步串行降至 <= 4 批并行 + 2s 短 TTL 投影缓存命中 < 5ms；`activity` SSE 热路径 PG 反查数 **0**。
- `read_diff` 子进程数从最多 61 个降至 **冷态 1~2 个 / 温态 0 个**（HEAD/index 输入指纹命中）；Worktree 删除阻塞时间 **< 1ms**（O(1) 同卷 rename + 后台清理）。
- Web 会话/Worker/Diff 切回 **0ms 零白屏**；流式输出 60fps 不阻塞打字/滚动（`rAF` + `isInputPending` + 块级增量 Markdown + `@tanstack/react-virtual`）；`Cmd+K` **首帧 < 16ms 瞬开**。

---

## 2. 波次划分与模块归属

| 波次 | 覆盖项 | 核心模块归属 |
|---|---|---|
| **S1** | HTTP Keep-Alive/gzip/Wire-Diet；串行 PG 并行化 / Activity SSE 零反查 / Bus 日志去全量重写 / Manager SSE 合帧；启动 Migration 单条 SQL / 懒启动后台服务 | `looper/agents/http_server.py`, `looper/agents/v1_domains/operator_chat_history.py`, `looper/agents/v1_domains/activity.py`, `looper/agents/projects.py` (`task_detail`), `looper/agents/overview.py`, `looper/agents/bus.py`, `looper/agents/channels/web.py`, `looper/agents/v1_domains/operator_chat_streams.py`, `looper/db/connection.py`, `looper/agents/serve.py` |
| **S2** | Diff 61→1 子进程 + HEAD/index 指纹缓存 + `git cat-file --batch` 池；Worktree 3 层加速（预建池 + APFS CoW + `checkout.workers=4`）+ `<1ms` 同卷 Trash Rename 异步删；`CodexSharedServerPool` 多会话复用 + 模型列表指纹缓存 | `looper/agents/task_changes.py`, `looper/agents/task_workspaces.py`, `looper/agents/runtimes/codex_steer.py`, `looper/agents/runtimes/codex.py`, `looper/agents/model_listing.py`, `looper/agents/keeper/` |
| **S3** | 零白屏切换（修复 `confirmed` 误清缓存 + SWR + 120ms 悬停/邻居预取）；流式性能（去每 token 排序与布局抖动 + `rAF`/`isInputPending` + 块级增量 Markdown + `@tanstack/react-virtual`）；首帧瞬开 `Cmd+K` + Per-Key Store 防扇出 | `web/package.json`, `web/src/lib/use-work-manager-conversation.ts`, `web/src/lib/use-work-conversation-state.ts`, `web/src/lib/work-task-conversation.ts`, `web/src/components/markdown.tsx`, `web/src/components/work-conversation.tsx`, `web/src/components/work-activity-feed.tsx`, `web/src/components/live-worker-panel.tsx`, `web/src/components/work-list.tsx`, `web/src/components/command-palette.tsx` |
| **S4** | 终端 PTY 保活 + 分帧输出调度 + WebGL；全键盘流 + `Mod+F` + 防误消红点（Presence 联动）+ 连续多文件 Diff & 草稿防丢；Desktop 首窗 `ready-to-show` 延后队列 + 后台节流租约 + 多窗口重启恢复 | `web/src/components/work-terminal-drawer.tsx`, `web/src/components/work-diff-viewer.tsx`, `web/src/lib/shortcuts-registry.ts`, `web/src/pages/work.tsx`, `desktop/src/main/main.ts`, `desktop/src/core/terminal-manager.ts`, `desktop/src/core/notification-policy.ts`, `desktop/src/core/popout-bounds.ts` |

---

## 3. 核心设计规格

### 3.1 Speed S1 — 传输协议、热路径查询与冷启动
1. **HTTP/1.1 Keep-Alive + `gzip` 压缩**（`http_server.py`）：
   - `_handle_connection` 升级为持久连接请求循环：HTTP/1.1 且请求头未带 `Connection: close`、非 SSE/WebSocket/streaming 响应且存在明确 `Content-Length` 时，返回 `Connection: keep-alive`、`Keep-Alive: timeout=30, max=200` 并等待下一请求（空闲超时 30s 优雅关闭，服务端停机时即时释放空闲连接）。
   - 请求头含 `Accept-Encoding: gzip` 且响应非 SSE、状态码非 204/304、未携带 `Content-Encoding`、体长 > 1024B、MIME 为 JSON/text/JS/CSS/SVG 时，自动 `gzip.compress(..., compresslevel=5)` 并加 `Content-Encoding: gzip` 与 `Vary: Accept-Encoding`（`Content-Length` 匹配压缩后字节）。
2. **Wire-Diet 聊天历史瘦身**（`operator_chat_history.py`）：
   - `operator_chat.messages` 支持可选参数 `wire_diet: bool = False`（默认 `False` 兼容全量客户端）：开启时将超长历史消息体（> 2048 字符）截断为预览并附 `content_truncated: true`、`full_content_length`；提供轻量单条详情读取接口 `operator_chat.message_detail` 按需展开完整内容。
3. **热路径 PG 瀑布并行化 + 0-PG Activity SSE**（`projects.py`, `overview.py`, `activity.py`）：
   - `task_detail` 将 22 步串行 `await` 拆分为 2 批 `asyncio.gather`（依赖 `task` 主记录后的独立只读视图全部并发）；加轻量 2s 短 TTL 有界 LRU 投影缓存（基于 `raw` 任务/步骤指纹校验，并由 `Broadcaster`/v1 写路径按 `task_id` 立即失效，实时叠加内存态 `usage_hold`）。
   - `build_overview` 将独立汇总查询改 `asyncio.gather` 并发。
   - `activity.py` 的 SSE 订阅循环直接消费 `Broadcaster` 事件中携带的结构化 activity payload（跳过非 activity 主题事件，不反查 PG），仅在首次连接、`since_seq` 追赶、旧式薄通知或订阅队列溢出时回退 DB catch-up。
4. **Bus Journal 去同步 `fsync` 与全文件重写**（`bus.py`）：
   - 保持 `O_APPEND` 文件描述符顺序写入，移除每条消息同步 `os.fsync()`（改为 100ms 后台组刷盘与阈值/安全关停刷盘）；`claim_notice` / `checkpoint_answer` / `mark_consumed` / `save_reply_parts` 改为追加 delta 记录，启动重放按 `message_id` 折叠最新状态，达到压缩阈值或关停时原子 compaction。
5. **Manager / WebChannel SSE 30ms 合帧**（`channels/web.py`, `operator_chat_streams.py`）：
   - 对高频 `answer.delta` / `answer.thinking` 做 30ms 或 256 字符合帧；`agent.tool.start` / `answer.final` / `agent.phase` / `error` 等屏障事件立即 flush，合帧后统一脱敏与 SSE 写入，消除逐 token 脱敏与 `drain()` 开销。
6. **启动 1 条 SQL 校验 Migration + 懒启动空闲循环**（`db/connection.py`, `serve.py`）：
   - 启动检查时执行 1 条 `SELECT name FROM schema_migrations` 载入 `set[str]`，通过连接代理在 O(1) 内存中直接响应所有已应用 migration 存在性探测（并随同事务内的 `INSERT`/`DELETE` 同步维护集合）。
   - 对默认关闭且未配置的后台轮询服务（如无数据源的 `source_service`、未开启的 `ledger_reconciler`）跳过常驻定时轮询，改由配置变更事件即时唤醒启动。

### 3.2 Speed S2 — Git / Worktree 极速化与 Codex 多路复用
1. **Diff 61→1 子进程 + 零 Git 输入指纹 + `git cat-file --batch` 池**（`task_changes.py`）：
   - 通过异步 `stat`/`read` 计算 `.git/HEAD`、ref/`packed-refs`、`.git/index` 与变更文件指纹（含 racy-git 边界保护），命中 LRU 缓存时 0 次 git 子进程调用。
   - 批量 `git diff` 一次拉取并按文件切分；引入有界 `GitCatFileBatchPool` 复用对象读取进程。
2. **Worktree 3 层加速 + `<1ms` O(1) 同卷 Trash Rename 删除**（`task_workspaces.py`）：
   - 创建路径按预建池 → 同卷 CoW 克隆 → `-c checkout.workers=4` 降级；删除路径同卷原子 rename 移至 trash 并由后台异步队列串行清理。
3. **`CodexSharedServerPool` + 模型列表指纹缓存**（`runtimes/codex_steer.py`, `runtimes/codex.py`, `model_listing.py`）：
   - 复用常驻 `codex app-server` 进程承载多并发会话，并为空闲回收与崩溃隔离提供兜底；模型列表按配置指纹缓存。

### 3.3 Speed S3 — Web 零白屏切换、丝滑流式渲染与瞬开 `Cmd+K`
1. **SWR 零白屏切换与悬停/邻居预取**：修复切换会话误清缓存，命中缓存即刻渲染旧帧并后台静默校验，支持悬停与邻居预取。
2. **`rAF` + `isInputPending` 合帧调度 + 块级增量 Markdown + `@tanstack/react-virtual`**：消除每 token 全量排序与 DOM 布局抖动，已定型块零重解析，长会话启用虚拟列表。
3. **Per-Key Store 与首帧 `<16ms` 瞬开 `Cmd+K`**：按 key 精确订阅防扇出，命令面板首帧仅渲染内存索引并在首帧后静默刷新。

### 3.4 Speed S4 — 终端保活、全键盘流、防误消红点、连续 Diff 与 Desktop 原生加速
1. **PTY 保活 + 分帧输出调度 + WebGL**：任务切换保留活跃 PTY（LRU 上限），xTerm 引入 WebGL 与时间预算输出队列。
2. **全键盘流 + `Mod+F` 会话内搜索 + Presence 防误消红点 + 连续多文件 Diff 与草稿防丢**。
3. **Desktop 冷启动延后队列、后台节流租约与多窗口重启恢复**。

---

## 4. 验收与回归门禁

- **契约与守卫**：OpenAPI 与操作级别变更同步校验 `tests/test_api_v1_document.py`、`tests/test_api_v1_registry.py`、`tests/test_async_file_io_ratchet.py`、`tests/test_asyncio_wait_for_ratchet.py` 与 `tests/test_changelog_fragment_check.py`。
- **性能自证（实测指标）**：
  - S1：Keep-Alive 单 TCP 复用多请求验证、`gzip` 响应头与解压校验、`activity` SSE 推送期间 0 次 PG `list_activity` 查询单测、`bus.py` 追加 delta 重放与压缩单测、Manager SSE 合帧单测、`task_detail` 并行化与缓存单测、startup migration 单条 SQL 计数单测。
  - S2–S4：分别通过对应的子进程计数、删除耗时、前端 `vitest` 与 Desktop/UX 门禁验证。
