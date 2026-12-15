# 工作台双栏分屏、工作区文件预览与实时 Web 设计预览（W1）

- **状态**：实施中（v0）
- **适用范围**：`looper/agents/task_files.py`、`looper/agents/v1_domains/task_files.py`、`web/src/` 工作台
- **目标**：在任务工作台中补齐「对话 + 检查器」双栏分屏布局、只读工作区文件树与富预览、本地开发服务端口探测以及内嵌 Web 实时预览与点选元素 Design Mode。

---

## 1. 背景与目标

在任务执行与代码迭代过程中，操作者通常需要一边与规划者或任务管家持续对话，一边实时检查代码改动、查阅工作区内的文档/图片/产物文件，或者预览本地启动的 Web 开发服务并精准指明需要调整的页面元素。

原有工作台存在三处体验断点：

1. **单栏互斥切换**：对话与 `代码改动` 占据同一中央区域，无法一边查看改动或文件一边在聊天框内组织指令。
2. **工作区产物不可直接浏览**：右侧仅列出 Git 改动文件清单，未改动或生成的 Markdown 文档、配置文件、图表与图片无法在工作台内直接预览并一键引用到对话。
3. **前端实时预览割裂**：本地开发服务器（如 Vite、Next.js、Python HTTP 服务）需要切出控制台手动核对端口并在外部浏览器间复制页面元素信息，缺少内嵌预览与结构化元素上下文捕获。

本方案提供一套轻量、只读、强边界约束的前后端协同实现：

- **后端只读能力**：新增 3 个操作者专属 `ActionLevel.MACHINE` 接口：`tasks.files_list`、`tasks.file_read` 与 `tasks.ports_list`，严格复用任务工作区边界解析与无写副作用原则。
- **前端分屏与预览组件**：新增可拖拽双栏容器 `WorkSplitPane`、工作区文件树与富预览 `WorkFileExplorer`、本地端口探测与内嵌 Web 实时预览 + Design Mode 组件 `WorkLivePreview`，并无破坏地接入 `WorkPage`。

---

## 2. 后端设计（只读任务文件与本地端口探测）

### 2.1 工作区解析与安全边界

`looper/agents/task_files.py` 复用 `looper/agents/task_changes.py` 的任务与 worktree 归属规则，且永不触发工作区准备或重开（只读）：

1. 通过 `tasks.get_task(task_id)` 校验任务存在（不存在返回 `404`）。
2. 通过 `task_worktrees.get(task_id)` 读取任务的 worktree 记录：
   - 若任务为 `worktree` 模式但尚无记录，或记录状态为 `removed`，返回 `kind: "unavailable"`（`reason: "workspace_missing"`），绝不越界回退读取主仓库目录。
   - 若为活跃 worktree，以 `Path(row["path"])` 拼接合法相对 `subdir`（校验无绝对路径、无 `..` 且解析后仍位于 worktree 根内）作为根目录。
   - 若为原地模式（`in_place`），以 `task.get("workspace_dir") or task.get("work_dir")` 作为根目录。
3. 所有文件系统遍历、打开与子进程调用均通过 `await asyncio.to_thread(...)` 在事件循环外执行，绝不阻塞异步主循环，且不使用 `asyncio.wait_for`。

### 2.2 接口契约

全部接口均为 `POST`、`risk="read"`、`operator_only=True`、`level=ActionLevel.MACHINE`，无模型工具暴露：

| Operation ID | 路由 | 请求体 | 关键返回字段 |
| --- | --- | --- | --- |
| `tasks.files_list` | `/api/v1/tasks/files_list` | `{ task_id, max_entries?: 1..2000 (默认 500) }` | `{ task_id, kind: "ok"\|"unavailable", entries: [{ path, kind: "file"\|"dir", size }], truncated, reason }` |
| `tasks.file_read` | `/api/v1/tasks/file_read` | `{ task_id, path, max_bytes?: 1..1048576 (默认 262144) }` | `{ task_id, kind: "ok"\|"unavailable", path, encoding: "utf-8"\|"base64"\|null, mime_type, content, size, truncated, binary, reason }` |
| `tasks.ports_list` | `/api/v1/tasks/ports_list` | `{ task_id }` | `{ task_id, ports: [{ port, host, process, pid, url }] }` |

### 2.3 路径防护、内容解码与端口探测

- **目录树排除与符号链接拒绝**：`read_file_tree` 跳过 `.git`、`node_modules`、`.venv`、`__pycache__`、`dist`、`target`，并跳过符号链接条目（防止逃逸工作区或成环），按目录优先、路径字典序稳定输出，超出 `max_entries` 立即停止并置 `truncated: true`。
- **防穿越与防 TOCTOU**：`read_file_content` 先拒绝绝对路径、空路径、NUL 字节、反斜杠与 `..` 段；随后逐级以 `dir_fd` + `O_NOFOLLOW` 打开目录与目标文件，校验 `resolve().is_relative_to(resolved_root)` 与 `S_ISREG`，读取上限为 `max_bytes`（默认 256 KiB）。
- **富媒体与二进制判定**：
  - 图片扩展名（`.png`/`.jpg`/`.jpeg`/`.gif`/`.webp`/`.svg`）：返回 `encoding: "base64"`、`mime_type` 与 `data:<mime>;base64,...` Data URI。
  - 文本/代码/Markdown/JSON：验证无 NUL 字节且可按 UTF-8 解码（截断边界兼容多字节尾字符），返回 `encoding: "utf-8"`。
  - 其余二进制文件：返回 `binary: true`、`encoding: null`、`content: ""`。
- **本地端口探测**：`list_local_ports` 使用 argv 列表调用 `lsof -nP -a -u <uid> -iTCP -sTCP:LISTEN`（无 shell、2 秒超时），仅保留绑定在 `127.0.0.1` / `localhost` / `[::1]` 的本机监听端口，自动排除 Looper 自身监听端口、自身 PID 与 PostgreSQL 常用端口（`5432`、`54329`）。当 `lsof` 不存在、超时或返回非零时静默降级为空列表 `[]`。

---

## 3. 前端设计（分屏工作台、文件预览与实时设计预览）

### 3.1 `WorkSplitPane`（双栏可拖拽分屏）

- 左侧承载当前任务对话流（保留原有聊天记录与输入框，不丢失草稿状态）。
- 右侧为可调整宽度的检查器面板，内置标签切换：**`代码改动`** | **`文件与产物`** | **`实时预览`**，并提供关闭分屏按钮。
- 中间分隔条实现 `role="separator"`，支持鼠标指针拖拽与键盘方向键（`ArrowLeft` / `ArrowRight` / `Home` / `End`）调节左右比例（范围 `28%`–`72%`）。

### 3.2 `WorkFileExplorer`（工作区文件树与富预览）

- 展示可折叠的目录树与路径实时过滤框，命中过滤词时自动展开匹配目录。
- 点击任意文件后就地预览：
  - Markdown（`.md`/`.mdx`/`.markdown`）复用现有 `<Markdown>` 渲染，并支持切换源码视图；
  - 图片渲染为 `<img>`（超限截断时提示）；
  - 代码与文本以等宽字体带行号展示；
  - 二进制文件展示只读提示与字节大小。
- 提供一键 **`引用到对话 (@path)`** 按钮，同时为每个文件节点开启 HTML5 拖放载荷（`application/x-looper-file-path` 与 `text/plain` 均为 `@<path>`），拖入对话输入框即可直接插入路径引用。

### 3.3 `WorkLivePreview`（端口胶囊、内嵌预览与 Design Mode）

- 顶部自动调用 `tasks/ports_list` 展示可一键切换的本机开发服务端口胶囊，并配有可编辑 URL 地址栏（仅允许 `http://` / `https://`）、刷新、视口切换（`桌面` / `平板` / `手机`）与外部新标签打开按钮。
- **`Design Mode (点选元素)`**：
  - **同源 iframe**：在 iframe 文档内挂载悬停高亮框与捕获阶段点击监听，提取 `tagName`、`selector`、`textSnippet`、`outerHTMLSnippet`、`computedStyles`（`display`/`color`/`backgroundColor`/`fontSize`/`padding`/`margin`/`width`/`height`）与 `rect`，格式化为结构化 Markdown 块写入对话输入框；退出模式或卸载时彻底清理监听与覆盖层。
  - **跨域降级**：以 `try/catch` 安全检测 `contentDocument` 访问异常（绝不抛出未捕获 `SecurityError`），展示清晰提示并提供快捷捕获栏（`选中区域/选择器备注` 输入 + `填入当前预览 URL 到对话` 按钮），确保本地跨域开发服务（如 `:5173` 与 `:8767`）同样顺畅闭环。

### 3.4 工作台集成（`WorkPage`）

- 任务顶栏在既有 `对话` | `代码改动` 旁新增 `文件`、`预览` 标签与 **`分屏`** 开关按钮，保持既有路由、快捷键与历史行为完全向后兼容。
- 当操作者在文件浏览器或实时预览触发「引用到对话 / 插入元素上下文」时，直接追加写入当前任务会话的 `WorkConversationState` 草稿并聚焦输入框（非分屏模式下自动切回对话标签以便立即编辑发送）。

---

## 4. 风险、边界与验证策略

- **权限与数据泄露风险**：全部后端接口均标记 `operator_only=True`、`ActionLevel.MACHINE`；文件读取严格限制在当前任务的合法 worktree/workspace 目录下，`O_NOFOLLOW` 彻底阻断符号链接逃逸与 TOCTOU；预览地址拒绝 `javascript:` 等非 HTTP(S) 协议。
- **性能与大文件风险**：文件树默认上限 500 条（硬上限 2000），单文件默认上限 256 KiB（硬上限 1 MiB），`lsof` 硬超时 2 秒且放进工作线程，避免拖慢服务或浏览器。
- **验证清单**：
  - Python 单测：`tests/test_task_files.py` 覆盖目录树排除规则、截断、路径穿越与符号链接逃逸拒绝、文本/图片/二进制读取、`lsof` 输出解析与超时/缺失降级、v1 Schema 校验。
  - 仓库约束测试：`test_api_v1_document.py`、`test_tool_levels.py`、`test_task_drafts_db.py`、`test_async_file_io_ratchet.py`、`test_asyncio_wait_for_ratchet.py`、`test_model_use_launch_sites.py`、`test_changelog_fragment_check.py`。
  - 前端测试与构建：`web/src/components/work-split-preview.test.tsx` + 全量 Vitest 与 `npm run build`。
