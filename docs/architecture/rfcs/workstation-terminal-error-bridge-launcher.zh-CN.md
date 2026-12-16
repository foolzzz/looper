# RFC：工作区终端报错回传智能体与 Worktree 应用启动器

- **状态：** 实现中
- **相关：**
  - [总体架构文档](../agent-system.md)
  - [产品与界面设计](../../design.md)
  - `web/src/components/work-terminal-drawer.tsx`
  - `desktop/src/preload/preload-workspace.ts`
  - `web/src/lib/api.ts` / `looper/agents/v1_domains/operator_chat_streams.py`

---

## 1. 背景与目标

`WorkTerminalDrawer` 已提供基于 Electron Desktop Bridge 的多标签 PTY 终端与一键接管原生 CLI（`claude`、`codex`、`agy`）。在日常排障和本地验证中仍存在三处高频断层：

1. **终端报错交回智能体成本高**：用户在工作区终端运行测试或构建失败后，需要手动框选、清理 ANSI 转义序列、复制并切回对话粘贴上下文。
2. **Worktree 外部应用跳转不顺手**：终端头部仅显示截断后的 `cwd` 路径，缺少一键复制目录路径以及在 `Looper.app` 本地服务端环境下直接用外部编辑器/终端/访达（Cursor、VS Code、Finder、Terminal 等）打开当前目录的入口。
3. **原生 CLI 接管缺 Grok 支持**：`buildCliResumeCommand` 尚未覆盖 `grok` 运行时的会话续接命令。

本方案在不破坏既有 `WorkTerminalDrawer` 属性与测试契约的前提下，补齐上述三项闭环能力，并为新增控件提供 `useWorkLocale()` 双语支持。

---

## 2. 方案设计

### 2.1 Props 向后兼容扩展

`WorkTerminalDrawer` 仅追加两个可选属性，既有调用方无需任何修改：

- `taskId?: string | null`：当前关联任务 ID，用于在未传入 `onSendToAgent` 时直连任务会话投递诊断提示词。
- `onSendToAgent?: (prompt: string) => void | Promise<void>`：上层工作台自定义投递回调（最高优先级）。

### 2.2 原生 CLI 续接命令扩展

`buildCliResumeCommand(runtimeType, sessionId)` 保留 `claude-code`/`claude`、`codex`、`agy` 的既有行为与 `SAFE_CLI_SESSION_ID` 注入校验，并新增 `grok` 分支：

- 合法 `sessionId`：`grok --continue <sessionId>`
- 无 `sessionId` 或校验不通过：`grok`

### 2.3 终端报错片段提取启发式与边界（`extractTerminalErrorSnippet`）

导出纯函数 `extractTerminalErrorSnippet(rawOutput: string, maxChars = 4000): string | null`：

1. **清理与空值判断**：先调用 `stripAnsi(rawOutput)` 去除 ANSI 转义码，规范化 CRLF/CR 换行，移除行尾空白与空行；若无非空行或 `maxChars <= 0`，返回 `null`。
2. **自底向上高信号标记扫描**：
   - 高信号报错标记集合：
     - 块起始锚点：`Traceback (most recent call last):`、`FAIL `、`FAILED `、`panic:`、`error[E`、`npm ERR!`
     - 行内/终态错误标记：`AssertionError`、`Error:`、`exit code`（大小写不敏感）、`SyntaxError`、`TypeError`
   - 先从末尾向上定位最近一条匹配任意高信号标记的行 `lastMatchIdx`：
     - 若命中 `npm ERR!`，继续向上收纳连续的 `npm ERR!` 行作为块起点；
     - 若命中行内/终态标记（如 Python 堆栈末尾的 `TypeError` 或 Vitest 失败中的 `AssertionError`），向上最多回溯 60 行寻找最近的块起始锚点（如 `Traceback (most recent call last):` 或 `FAIL `），确保完整保留堆栈头部与失败摘要；
     - 提取从块起点至末尾的诊断文本。
   - 若未命中任何高信号标记，则回退取末尾最多 **40 行**非空输出。
3. **字符上限截断（严格 `<= maxChars`）**：
   - 报错块超长时，采用「40% 头部 + `\n...\n` + 60% 尾部」保留错误块起点与最终异常信息（极短上限 `< 40` 时退化为尾部截断）。
   - 无标记回退超长时，采用尾部截断（保留最新输出）。

### 2.4 一键「报错发给智能体」投递链路与回退

终端工具栏新增 **`报错发给智能体` / `Send Error to Agent`** 按钮：

- **可用条件**：当前活动标签存在文本选区（`xterm.getSelection()` 或处于终端面板内的 `window.getSelection()`）**或**输出缓冲区非空；发送中禁用以防重复触发。
- **片段优先级**：优先使用用户显式选区（去 ANSI 并限长 4000 字符），否则使用 `extractTerminalErrorSnippet(plainBuffer)`。
- **提示词格式**：结合当前语言与可选 `cwd` 组织简明中/英文诊断提示词，并将片段包裹在 ```` ```text ... ``` ```` 代码块中。
- **三级投递顺序**：
  1. 若传入 `onSendToAgent`，调用 `await onSendToAgent(prompt)`；
  2. 否则若传入非空 `taskId`：
     - 通过真实的 `/api/v1/operator_chat/send` 契约（`sendChat`）先尝试 mid-turn steer 投递：`sendChat(prompt, "task-chat:" + taskId, randomId(), { kind: "task", task_id: taskId }, { delivery: "steer" })`；
     - 当服务端关闭 mid-turn steer（如 `mid_turn_input_off`）或拒绝 steer 时（`SessionEndedError` 除外），自动回退为标准排队投递 `sendChat(prompt, "task-chat:" + taskId, randomId(), { kind: "task", task_id: taskId })`；
     - 若最终投递仍失败，在终端内联 `role="alert"` 区域显式提示错误，不静默吞错。
  3. 否则（未传入 `onSendToAgent` 与 `taskId`），将格式化后的诊断提示词复制到剪贴板，并在终端内联 `role="status"` 区域展示确认提示。

> 注：经核查 `looper/agents/v1_domains/operator_chat_streams.py` 与 `web/src/lib/api.ts`，后端不存在独立的 `/api/v1/operator_chat/steer` 路由，任务会话 steer 统一通过 `/api/v1/operator_chat/send` 的 `delivery: "steer"` 字段承载，且 `target: { kind: "task", task_id }` 强制要求携带 `message_id`。上述设计严格对齐真实服务端协议。

### 2.5 Worktree 应用启动器与复制目录

当 `cwd` 非空时，在终端头部区域展示目录快捷操作：

1. **复制目录（`复制目录` / `Copy Path`）**：始终可用，一键将 `cwd` 复制到剪贴板并给出短时成功反馈。
2. **外部应用一键打开**：
   - 探测 `window.looperDesktop?.listApps` 与 `window.looperDesktop?.openPath`；
   - 若同时提供 `window.looperDesktop?.getContext`，先校验 `isLocalServer !== false`，确保连接远端 Looper 服务端时不尝试用本机应用打开远端路径；
   - 当返回已安装应用列表非空时，渲染紧凑的一键打开按钮（默认首个应用，如 Cursor / VS Code / Finder / Terminal）与多应用 `<select>` 切换器，点击调用 `openPath(cwd, app.id)`；
   - 当 `openPath` 返回 `{ ok: false, error }` 或抛出异常时，通过内联 `role="alert"` 展示失败原因。

---

## 3. 边界与异常兜底

- **剪贴板受限**：`navigator.clipboard?.writeText` 不可用或被拒时捕获异常，向用户展示内联错误提示而不中断终端运行。
- **异步卸载与竞态**：组件卸载或切换 `cwd`/`open` 时取消未完成的 `listApps` 异步结果写回，并清理反馈定时器。
- **长输出性能**：`TerminalTabPane` 仅在输出缓冲区从空变为非空或清空时更新 `hasOutput` 布尔态，避免每次 PTY 数据分片触发外层重渲染。
- **选区隔离**：`window.getSelection()` 仅在选区为空锚点（测试 mock）或锚点位于当前终端容器内时生效，避免误取页面其他区域文本。
- **既有契约兼容**：`useWorkLocale()` 在未显式设置 `looper.locale = "en"` 时默认中文，保证所有现有按钮文案、`aria-label` 与回归测试零破坏。

---

## 4. 验证方案

1. **单元测试**（`web/src/components/work-terminal-drawer.test.tsx`）：
   - `buildCliResumeCommand`：`grok` 合法/非法/空会话 ID 与既有运行时回归验证；
   - `extractTerminalErrorSnippet`：空输入、ANSI 剥离、Python Traceback 块提取、Vitest/Jest `FAIL` 块提取、无标记末尾 40 行回退、`maxChars` 截断上限；
   - 「报错发给智能体」按钮：`onSendToAgent` 回调路径、`taskId` 下 steer 成功与 steer 失败回退标准 `sendChat` 路径、无 `taskId` 剪贴板回退路径、以及文本选区优先逻辑；
   - Worktree 启动器：`listApps` 渲染、`openPath(cwd, appId)` 调用与失败内联报错、以及「复制目录」剪贴板写入。
2. **构建与仓库门禁**：
   - `npx vitest run src/components/work-terminal-drawer.test.tsx`
   - `npx vitest run src/components/fork-oauth-cli.test.tsx`
   - `npm run build`（TypeScript 类型检查与 Vite 生产打包）
   - `uv run --extra test python -m pytest tests/test_changelog_fragment_check.py`
