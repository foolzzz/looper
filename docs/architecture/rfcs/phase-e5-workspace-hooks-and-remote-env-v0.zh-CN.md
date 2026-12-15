# Phase E5：声明式 Worktree 生命周期钩子与可插拔远程 SSH / DevBox 执行环境（v0）

## 1. 背景与目标

当前 Looper 的任务工作区（`looper/agents/task_workspaces.py`）支持为任务创建独立 git worktree 并按需建立符号链接（`workspace_links`），但缺少两类在多项目工程协作中高频出现的能力：

1. **声明式 Worktree 生命周期钩子**：在新建 worktree 后自动拷贝本地未跟踪的配置文件（如 `.env.local`、本地开发配置），执行项目初始化命令（如安装依赖、生成本地产物），并在 worktree 清理前执行收尾命令。
2. **可插拔远程执行环境提供器（Environment Provider）**：除了本机直接运行（`local`）外，项目可声明通过受控 SSH 连接远程 DevBox（`ssh_devbox`）或通过声明式 Shell Recipe（`recipe`：`create / resume / suspend / destroy`）管理云端开发机生命周期。

本设计聚焦以下硬性目标：

- **默认关闭、显式 Opt-in**：`hooks_enabled` 默认为 `false`；关闭时绝不读取仓库内配置文件（`.looper/workspace.yaml` / `looper-workspace.yaml`），也绝不执行任何仓库命令，保证存量项目与不可信仓库零行为变化。
- **纵深安全隔离**：文件拷贝严格限定在项目与 worktree 目录内（禁止路径穿越与符号链接跟随）；钩子命令运行在独立进程组并支持超时整组清理；SSH 主机名严格白名单校验且采用参数数组直调，禁止本地 shell 插值与选项注入。
- **Write-Ahead 实例账本**：外部环境创建前先落库 `provisioning` 状态记录，防止进程异常退出、超时或网络中断导致云端 DevBox 孤儿泄漏；回收动作显式经过 `destroying -> destroyed` 状态机并可重试。

---

## 2. 数据库 Schema（Migration `2690`：`workspace_env_provider`）

新增独立迁移模块 `looper/db/migrations/workspace_env_provider.py`（`name = "workspace_env_provider"`, `order = pending_order = 2690`），包含两张表：

### 2.1 `project_workspace_envs`

每个项目一条可选配置行（删除项目时级联删除）：

| 字段 | 类型与约束 | 说明 |
|---|---|---|
| `project_id` | `TEXT PRIMARY KEY REFERENCES projects(id) ON DELETE CASCADE` | 关联项目 ID |
| `hooks_enabled` | `BOOLEAN NOT NULL DEFAULT false` | 钩子总开关，仅由操作者通过数据库配置控制 |
| `copy_files` | `JSONB NOT NULL DEFAULT '[]'::jsonb` | 相对路径列表，新建 worktree 时从源工作区复制 |
| `setup_command` | `TEXT NOT NULL DEFAULT ''` | Worktree 创建并复制文件后执行的初始化命令 |
| `teardown_command` | `TEXT NOT NULL DEFAULT ''` | Worktree 移除前执行的清理命令 |
| `hook_timeout_seconds` | `INTEGER NOT NULL DEFAULT 120` | 钩子与环境命令超时秒数（有效范围 `5..1800`） |
| `provider_kind` | `TEXT NOT NULL DEFAULT 'local' CHECK (provider_kind IN ('local', 'ssh_devbox', 'recipe'))` | 环境提供器类型 |
| `ssh_host` | `TEXT NOT NULL DEFAULT ''` | `ssh_devbox` 目标主机（`user@host` 或 SSH alias） |
| `remote_workdir` | `TEXT NOT NULL DEFAULT ''` | 远程目标工作目录 |
| `create_command` | `TEXT NOT NULL DEFAULT ''` | `recipe`（或 `ssh_devbox` 扩展）环境创建命令 |
| `resume_command` | `TEXT NOT NULL DEFAULT ''` | 恢复已挂起环境的命令 |
| `suspend_command` | `TEXT NOT NULL DEFAULT ''` | 挂起环境的命令 |
| `destroy_command` | `TEXT NOT NULL DEFAULT ''` | 销毁/回收环境的命令 |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 最后更新时间 |

### 2.2 `workspace_env_instances`（Write-Ahead 实例账本）

追踪已发起创建的本地/远程/云端环境实例：

| 字段 | 类型与约束 | 说明 |
|---|---|---|
| `instance_id` | `TEXT PRIMARY KEY` | 实例唯一标识（`env-<12位hex>`） |
| `project_id` | `TEXT NOT NULL` | 所属项目 ID |
| `task_id` | `TEXT NULL` | 可选关联任务 ID（测试连通可为空） |
| `provider_kind` | `TEXT NOT NULL CHECK (provider_kind IN ('local', 'ssh_devbox', 'recipe'))` | 创建时使用的提供器类型 |
| `state` | `TEXT NOT NULL CHECK (state IN ('provisioning', 'ready', 'suspended', 'destroying', 'destroyed', 'failed'))` | 显式实例生命周期状态 |
| `endpoint_meta` | `JSONB NOT NULL DEFAULT '{}'::jsonb` | 连通端点元数据（如主机名、解析后的工作目录、自定义输出元数据） |
| `last_error` | `TEXT NOT NULL DEFAULT ''` | 最近一次失败原因摘要（截断至 1000 字符） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 最近状态变更时间 |

索引：`idx_workspace_env_instances_project (project_id, created_at DESC)` 与 `idx_workspace_env_instances_task (task_id) WHERE task_id IS NOT NULL`。

---

## 3. 声明式 Worktree 生命周期钩子

模块：`looper/agents/workspace_hooks.py`，集成至 `looper/agents/task_workspaces.py`。

### 3.1 严格 Opt-in 与配置合并优先级

1. 入口处首先检查数据库配置中的 `hooks_enabled`：若为 `false` 或缺失，立即返回空结果，不读取磁盘上的 `.looper/workspace.yaml` / `looper-workspace.yaml`，也不执行任何文件复制或命令。
2. 当 `hooks_enabled = true` 时，按优先级合并配置：
   - **显式 DB 配置优先**；
   - **仓库声明回退**：依次查找 `<project_dir>/.looper/workspace.yaml` 与 `<project_dir>/looper-workspace.yaml`（仅 `yaml.safe_load`，体积上限 `32 KiB`，打开时拒绝符号链接）。
   - 仓库 YAML 中的 `hooks_enabled` 字段**始终被忽略**，防止不可信代码仓自我激活钩子。

### 3.2 `copy_workspace_files` 安全约束

对 `copy_files` 中每条相对路径执行以下校验：

- **数量上限**：单次最多 `32` 个文件，超出直接报错拒绝。
- **路径白名单**：禁止绝对路径、空字节、`.` / `..` 路径段与 Windows 盘符风格前缀。
- **边界与防符号链接**：逐级检查源目录与目标目录的中间路径组件均非符号链接；使用 `os.O_RDONLY | os.O_NOFOLLOW` 打开源文件并校验 `stat.S_ISREG`（拒绝目录、FIFO、设备文件与符号链接）；目标文件同样以 `O_NOFOLLOW` 写入，且解析后路径必须严格位于 `project_dir` 与 `worktree_dir` 内部。
- **容量上限**：累计拷贝字节数上限 `10 MiB`（写入过程中按实际读取字节流式校验，防止 TOCTOU 膨胀）。
- **缺失容错**：安全越界抛出 `WorkspaceHookError`；源路径不存在时记录至 `CopyReport.skipped` 而不误报为安全违规。

### 3.3 `run_hook_command` 进程组隔离与超时清理

- 异步子进程通过 `asyncio.create_subprocess_exec("/bin/sh", "-c", command, start_new_session=True, ...)` 启动，保证子进程与其派生进程归属独立进程组（PGID == child PID）。
- 使用 Python `asyncio.timeout(timeout_seconds)` 控制执行时限（不使用 `asyncio.wait_for`）。
- 触发超时后向整个进程组发送 `SIGTERM`，等待短暂宽限期（2s）后若仍存活则发送 `SIGKILL`，彻底避免后台子进程残留。
- 返回结构化 `HookResult(ok, exit_code, stdout, stderr, timed_out, duration_ms)`，输出截断至安全长度。

### 3.4 与 `task_workspaces.py` 的集成

- `prepare(...)`：在 worktree 创建并建立 `workspace_links` 后，若项目启用了 `hooks_enabled`，执行 `run_setup`（拷贝文件 + 运行 `setup_command`）。拷贝或初始化失败时记录任务活动并抛出 `TaskWorkspaceError`，避免在未初始化的工作区启动任务。
- `finish(...)`：在移除 worktree 目录前，若项目启用了 `hooks_enabled` 且存在 `teardown_command`，尝试执行 `run_teardown`；收尾钩子失败仅记录告警，不阻塞 git 提交与 worktree 清理，确保任务收尾可靠。

---

## 4. 环境提供器与 Write-Ahead 账本

模块：`looper/agents/env_provider.py`。

### 4.1 `EnvironmentProviderDriver` 协议与实现

统一异步接口：`provision` / `resume` / `suspend` / `destroy`，返回结构化 `ProvisionResult`。

1. **`LocalDriver`（`local`）**：校验本地目录状态（通过 `asyncio.to_thread` 避免阻塞事件循环），返回本机工作区元数据。
2. **`SshDevboxDriver`（`ssh_devbox`）**：
   - 严格校验 `ssh_host` 符合 `^[a-zA-Z0-9._@-]{1,128}$`，禁止以 `-` 开头（防御 OpenSSH 选项注入如 `-oProxyCommand=...`），禁止多余或首尾 `@`。
   - 通过 `asyncio.create_subprocess_exec("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_host, remote_cmd, start_new_session=True, ...)` 以参数数组直调，杜绝本地 shell 插值。
   - `remote_workdir` 经控制字符校验与 `shlex.quote` 后传入远端检测命令（如 `cd -- <quoted> && pwd`）。
3. **`ShellRecipeDriver`（`recipe`）**：
   - 使用项目声明的 `create_command` / `resume_command` / `suspend_command` / `destroy_command`，复用进程组隔离执行器。
   - 自动注入环境变量：`LOOPER_ENV_INSTANCE_ID`、`LOOPER_PROJECT_ID`、`LOOPER_TASK_ID`、`LOOPER_ENV_PROVIDER_KIND`、`LOOPER_REMOTE_WORKDIR`。
   - 若命令标准输出最后一行是合法 JSON 对象，自动提取其键值对写入 `endpoint_meta`。

### 4.2 Write-Ahead 状态流转

```text
provision_instance:
  [DB INSERT state='provisioning']  ──►  driver.provision(...)
       ├── ok=True   ──►  [DB UPDATE state='ready', endpoint_meta=...]
       └── ok=False  ──►  [DB UPDATE state='failed', last_error=...]

reap_instance:
  [DB UPDATE state='destroying']    ──►  driver.destroy(...)
       ├── ok=True   ──►  [DB UPDATE state='destroyed', last_error='']
       └── ok=False  ──►  [DB UPDATE state='failed', last_error=...]
```

即便在 `driver.provision(...)` 期间发生超时或进程崩溃，数据库中已存在 `provisioning` 记录，操作者可在面板中一眼识别并触发一键回收。

---

## 5. `/api/v1/workspace_env/*` 接口契约与权限边界

域模块：`looper/agents/v1_domains/workspace_env.py`，全部标记 `operator_only=True`：

| Operation ID | Path | Risk | ActionLevel | Mobile `read_only` | 说明 |
|---|---|---|---|---|---|
| `workspace_env.get_project` | `POST /api/v1/workspace_env/get_project` | `read` | `INSIDE` | 允许 | 读取项目工作区钩子与环境配置及仓库 YAML 摘要 |
| `workspace_env.update_project` | `POST /api/v1/workspace_env/update_project` | `write` | `INSIDE` | 拒绝 | 更新项目钩子开关、拷贝列表、命令与提供器配置 |
| `workspace_env.list_instances` | `POST /api/v1/workspace_env/list_instances` | `read` | `INSIDE` | 允许 | 列出项目/任务关联的环境实例账本记录 |
| `workspace_env.provision_test` | `POST /api/v1/workspace_env/provision_test` | `write` | `MACHINE` | 拒绝 | 执行 Write-Ahead 测试建环境 / 连通性探测 |
| `workspace_env.reap_instance` | `POST /api/v1/workspace_env/reap_instance` | `write` | `MACHINE` | 拒绝 | 对指定实例执行销毁与账本回收 |

所有 5 个操作均登记在 `tests/operation_levels.json`，其中 `MACHINE` 级别操作登记在 `tests/test_tool_levels.py` 的 `DECIDED_OPERATIONS`；3 个写操作加入 `looper/agents/mobile_auth.py` 的 `_READ_ONLY_DENIED_OPS`。

---

## 6. Web 控制台入口

在项目设置页（`web/src/pages/project.tsx` 的 `settings` 标签页）挂载 `web/src/components/project-workspace-env.tsx` 卡片：**Worktree 钩子与执行环境（本地 / SSH & 云 DevBox / 自定义 Recipe）**，提供：

- `hooks_enabled` 开关、`copy_files`（按行编辑）、`setup_command`、`teardown_command` 与超时配置；
- 提供器类型切换（`local` / `ssh_devbox` / `recipe`），按所选类型展示 `ssh_host` + `remote_workdir` 或生命周期命令输入项；
- 活跃与历史 `workspace_env_instances` 列表，支持一键「测试连通 / 建环境」与针对单条实例的「回收实例」操作，展示真实输出与错误信息。

---

## 7. 验证计划

1. **钩子单测（`tests/test_workspace_hooks.py`）**：覆盖 opt-in 关闭时零读取/零执行、`.looper/workspace.yaml` 与 DB 合并优先级及 32 KiB 限制、`copy_workspace_files` 路径穿越与符号链接拒绝、32 文件与 10 MiB 限制、进程组超时清理，以及 `task_workspaces` 的 opt-in 集成行为。
2. **环境提供器与 DB 测试（`tests/test_env_provider_db.py`）**：覆盖 `ssh_host` 注入拦截、argv 构造无本地 shell 解释、Recipe 环境变量透传与 JSON 元数据解析、Write-Ahead 状态流转、v1 API 契约与 `mobile_auth` 只读拦截，以及迁移 `2690` 的 PostgreSQL 往返验证（在 `LOOPER_TEST_DATABASE_URL` 可用时执行）。
3. **契约与前端测试**：运行 `test_api_v1_document.py`、`test_tool_levels.py`、`test_changelog_fragment_check.py`，以及 `web/src/components/project-workspace-env.test.tsx` 和全量前端单测与构建。
