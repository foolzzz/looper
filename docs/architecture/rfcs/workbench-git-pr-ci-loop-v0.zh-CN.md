# RFC：Workbench Git & PR / CI 闭环面板（v0）

- **状态：** 实现中（W3）
- **相关：**
  - [总体架构文档](../agent-system.md)
  - [产品与界面设计](../../design.md)
  - `looper/agents/task_changes.py` / `looper/agents/v1_domains/task_changes.py`
  - `web/src/components/work-diff-viewer.tsx` / `web/src/pages/work.tsx`

---

## 1. 背景与目标

在 Looper Workbench 中，任务执行完成后操作者已经可以在中心面板查看 `对话` 与 `代码改动`（内置 Unified/Split Diff 及行级评论）。但交付闭环的后半段——**勾选文件提交、推送分支、创建 PR、查看 CI 检查状态与失败日志、以及将失败 CI / PR 评审意见一键交回智能体修复**——仍需要切出终端与浏览器手工来回复制上下文。

本方案在 Workbench 任务中心面板新增第三个模式页签 **`Git & PR`**，在不破坏现有三层编排与安全隔离边界的前提下，打通「改动审查 → 显式提交/推送 → 创建/跟踪 PR → CI 失败与评审意见一键交回智能体」的端到端研发闭环。

---

## 2. 安全边界与设计约束

1. **复用任务仓库与 Worktree 边界**：与 `task_changes.py` 保持一致，通过 `tasks.get_task` 与 `task_worktrees.get` 解析任务工作区，不触发工作区初始化或重开；已移除的 worktree、缺失目录或非 Git 目录显式返回 `unavailable` 及原因码。
2. **argv-only 零 Shell 拼接与超时限制**：
   - 所有本地 Git 命令通过 `looper.agents.git_safe.spawn` 以纯参数列表执行（禁用仓库自定义 hooks、drivers、fsmonitor、replacement refs 等不受信任代码），`git status` 统一使用 `--porcelain=v1 -z`，并通过 `asyncio.timeout(15)` 强约束超时与终止子进程。
   - 所有 GitHub CLI (`gh`) 调用通过 `asyncio.create_subprocess_exec("gh", ...)` 纯参数列表执行，使用最小白名单环境变量（严禁透传 `LOOPER_*`、`PG*`、模型 API Key 等服务端机密），同样受 `asyncio.timeout(15)` 限制。
   - 不在 `async def` 中直接执行同步文件系统或子进程阻塞调用，全部经由 `await asyncio.to_thread(...)` 或异步子进程完成；不使用 `asyncio.wait_for`。
3. **显式路径与敏感文件硬拦截**：
   - `tasks.git_commit_push` 强制要求非空显式路径列表，逐条经 `git add -- <paths...>` 暂存，绝不执行 `git add .` 或 `git add -A`。
   - 拒绝绝对路径、`..` 路径穿越、`.`、指向仓库/任务子目录之外的符号链接，以及常见敏感/锁文件（`.env`、`.env.*`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.jks`、`id_rsa`、`id_ed25519`、`credentials.json`、`.npmrc`、`.pypirc`、`uv.lock`）。
4. **分支与推送保护**：
   - 拒绝在 detached HEAD 上提交、推送或创建 PR。
   - 拒绝直接向 `main` 或 `master` 推送，拒绝从 `main` 或 `master` 创建 PR。
   - 绝不使用 `--force` / `--force-with-lease` / `--no-verify`。
5. **权限与只读设备门禁**：
   - 全部 4 个新操作均为 `operator_only=True`、`ActionLevel.MACHINE`（不暴露给模型工具或普通 API Client）。
   - 写操作 `tasks.git_commit_push` 与 `tasks.pr_create` 显式纳入 `mobile_auth._READ_ONLY_DENIED_OPS`，只读移动设备无法调用。

---

## 3. 接口与数据结构（`/api/v1`）

域模块：`looper/agents/v1_domains/task_git_pr.py`，实现模块：`looper/agents/task_git_pr.py`。

| Operation ID | Method & Path | Risk | Level | 说明 |
| --- | --- | --- | --- | --- |
| `tasks.git_status` | `POST /api/v1/tasks/git_status` | `read` | `machine` | 读取任务仓库当前分支、基准分支、ahead/behind、变更文件列表（含 staged 标记）与最近提交（最多 10 条）。 |
| `tasks.git_commit_push` | `POST /api/v1/tasks/git_commit_push` | `write` | `machine` | 校验并显式暂存指定路径、执行提交，按需推送到 `origin <branch>`。 |
| `tasks.pr_status` | `POST /api/v1/tasks/pr_status` | `read` | `machine` | 调用 `gh pr view` 与 `gh pr checks` 读取关联 PR、CI 检查与评审意见，并为最多 3 个失败检查抓取有界尾部日志片段（每条 `<= 2 KiB`）。 |
| `tasks.pr_create` | `POST /api/v1/tasks/pr_create` | `write` | `machine` | 可选先推送当前特性分支，随后调用 `gh pr create` 创建 PR（支持 Draft）。 |

### 3.1 返回契约要点

- `tasks.git_status`:
  - `{task_id, kind: "ok"|"unavailable", branch, base_branch, ahead, behind, files: [{path, status, staged}], commits: [{sha, subject, author, at}], reason}`
- `tasks.git_commit_push`:
  - 请求：`{task_id, paths: string[], message: string, push?: boolean}`
  - 返回：`{ok, commit_sha, branch, pushed, error}`
- `tasks.pr_status`:
  - `{task_id, kind: "ok"|"no_pr"|"gh_unavailable"|"unavailable", pr, checks, review_comments, reason}`
  - 当 `gh` 未安装或未登录时优雅降级为 `kind: "gh_unavailable"`；分支尚无 PR 时返回 `kind: "no_pr"`。
- `tasks.pr_create`:
  - 请求：`{task_id, title: string, body?: string, draft?: boolean, push_first?: boolean}`
  - 返回：`{ok, url, number, error}`

---

## 4. 前端交互设计

- **中心面板三页签**：在 `web/src/pages/work.tsx` 将 `任务工作区视图` 扩展为 `对话` | `代码改动` | `Git & PR`，切换任务时重置回 `对话`，不影响既有工作区交互与测试。
- **独立面板组件 `WorkGitPrPanel`**（`web/src/components/work-git-pr-panel.tsx`）：
  1. **分区一：Git 工作区与提交**
     - 显示当前分支徽章、`ahead/behind` 偏移量与基准分支；对 `main`/`master` 与 detached HEAD 显示保护提示。
     - 变更文件多选列表（自动排除敏感/锁文件默认不勾选，支持全选/取消与状态标记）。
     - Commit Message 输入框、**`提交`**、**`提交并推送`** 按钮，以及一键 **`让智能体拟定提交与 PR`**（向当前任务会话发送结构化请求）。
     - 最近提交历史摘要。
  2. **分区二：关联 PR、CI 检查与评审意见**
     - 已有关联 PR 时展示状态徽章、编号、标题、分支流向与外部链接；尚无 PR 时提供内联 **`创建 PR`** 表单（标题、描述、Draft 开关、创建前推送开关）；`gh` 不可用时清晰提示安装/登录指引。
     - CI 检查列表按通过/失败/进行中状态着色展示，失败检查支持展开日志片段，并提供一键 **`交给智能体修复`**。
     - 未解决的 PR 评审意见列表展示作者、文件路径/行号与内容，每条均提供一键 **`交给智能体修复`**。
     - 所有发送操作通过 `onSendToAgent(prompt)`（默认派发到任务对应 Planner / Task 对话并切回 `对话` 页签）完成闭环。

---

## 5. 验收与可观测性

- **单元测试**：
  - 后端 `tests/test_task_git_pr.py`：基于真实临时 Git 仓库覆盖状态读取、显式路径提交、本地 bare remote 推送、`.env`/`uv.lock`/路径穿越/symlink 逃逸/detached HEAD/`main` 分支推送拒绝、以及 mock `gh` 的 PR/CI/评审意见解析与失败日志截断。
  - 契约与安全门禁：`test_api_v1_document.py`、`test_tool_levels.py`、`test_git_safe.py`、`test_async_file_io_ratchet.py`、`test_asyncio_wait_for_ratchet.py`、`test_model_use_launch_sites.py`、`test_task_drafts_db.py`、`check_changelog_fragment.py`。
  - 前端 `web/src/components/work-git-pr-panel.test.tsx` 与全量 `npm test -- --run`、`npm run build`。
- **可观测性**：所有 Git / `gh` 子进程异常与拒绝边界通过结构化日志记录（不含敏感内容），操作结果均返回确定性状态码与可读错误消息，便于界面直接定位与排障。
