# macOS Standalone 一体化版本（`Looper.app` 内嵌 Backend + PostgreSQL）ERD

- **状态**：待评审确认（Draft v0）
- **目标版本**：macOS Apple Silicon（`arm64`）Direct Distribution（DMG / ZIP）
- **关联文档**：
  - [docs/architecture/agent-system.md](../agent-system.md)
  - [docs/architecture/rfcs/desktop-client-v0.zh-CN.md](desktop-client-v0.zh-CN.md)
  - [docs/architecture/rfcs/hot-upgrade-v0.zh-CN.md](hot-upgrade-v0.zh-CN.md)
  - [docs/architecture/rfcs/native-clients-release-and-testflight-v0.zh-CN.md](native-clients-release-and-testflight-v0.zh-CN.md)

---

## 1. 背景、目标与已确认的产品边界

### 1.1 背景

当前 `Looper.app`（`desktop/`）是一个基于 Electron + TypeScript 的原生工作台薄壳客户端：它已经实现了本机零密码自动登录（`server-address.json` + `operator-token` → `/api/sign_in_link`）、菜单栏常驻、多实例切换、全局热键（`⌘⇧L` / `⌥Space`）与本地 Worktree 打开，但仍强依赖用户提前通过命令行完成 `install.sh`、Python 3.11+、PostgreSQL 建库、`looper config init-ops` 与 `looper service install`。

对于桌面端新用户而言，安装门槛偏高；而从产品形态看，将 Looper Backend 与数据库内嵌进 `Looper.app`，实现“下载 DMG → 拖入 `/Applications` → 双击启动即用”的 Standalone 版本，是成为正式桌面级产品最直接的路径。

### 1.2 核心目标

1. **真·开箱即用**：在未安装 Python、Homebrew、PostgreSQL 或 Docker 的全新 macOS（Apple Silicon）机器上，双击 `Looper.app` 在 **8 秒内** 完成内嵌数据库初始化、后端启动与自动免密登录进入工作台。
2. **零后端业务分叉**：Standalone 运行与标准 `looper serve` 完全一致的 Python 代码与 PostgreSQL 语义，不引入第二套数据库方言或裁剪版逻辑。
3. **长时任务连续性**：关闭窗口或退出桌面 UI 时，正在运行的 Planner / Worker、`keeper` 守护进程、Lark/Telegram 长连接与定时调度默认不中断；覆盖升级 `.app` 时衔接既有 `keeper` 热升级机制。
4. **安全共存老环境**：不破坏本机已通过 CLI/源码部署的 `~/.looper` 服务，支持用户按需“接入现有服务”或“启用独立 Standalone 引擎”。
5. **可发布合规性**：本地默认零配置产出未签名 DMG 便于快速验证；配置 Developer ID 与 Apple Notarization 凭据后，可一键产出全量嵌套签名并通过 Apple 公证的正式分发包。

### 1.3 非目标（本阶段不做）

- **不支持 Mac App Store / App Sandbox**：Looper 核心职责是读写用户本地 Git 仓库、调用 `sandbox-exec`（macOS Seatbelt）隔离 Worker、执行宿主机 Coding Agent CLI，与 Mac App Store 沙箱机制本质冲突，仅面向 Direct Distribution（DMG / ZIP）。
- **不支持 Intel（`x86_64`）或 Windows/Linux Standalone**：首阶段严格聚焦 macOS `arm64`，与现有 `desktop/` 产物架构一致。
- **不内置第三方 Coding Agent CLI 二进制**：不捆绑 `claude` / `codex` / `cursor-agent` / `git` / `node` 等第三方闭源或巨型运行时；内置 API Runtime（`looper/agents/runtimes/api/`）保证配置 API Key 后零 CLI 开箱可用，外部 CLI 通过环境体检与登录 Shell 探测渐进解锁。
- **不引入 Sparkle 增量热更新**：首阶段延续现有 GitHub Releases 版本检测 + DMG 覆盖安装（预留版本化 Runtime 接口供后续接入自动更新）。

### 1.4 已确认的产品边界决策

| 决策项 | 确认结论 |
|---|---|
| 目标架构 | 仅 Apple Silicon（`arm64`） |
| 数据目录与共存 | 默认隔离至 `~/Library/Application Support/Looper/`（独立 `pgdata`、独立配置与独立端口）；启动时若探测到本机 `~/.looper` 服务，引导选择「接入现有本机服务（薄壳模式）」或「启用独立 Standalone 引擎」 |
| 签名与公证策略 | 沿用 `desktop/scripts/release-macos.sh` 模式：本地默认产出未签名 DMG，内置全量嵌套签名 + `notarize.mjs` 公证逻辑，注入 Developer ID / Apple API Key 环境变量即可正式签名发布 |

---

## 2. 总体架构与关键技术定型

### 2.1 为什么采用“Relocatable Python + Embedded PostgreSQL + 版本化后台托管”（方案 A）

基于当前仓库实查，另外两条常见捷径在本项目均存在结构性硬伤：

1. **禁止使用 PyInstaller / Nuitka 单文件冻结 Python 后端**：
   - `looper/agents/kept_run.py` 直接以 `sys.executable -m looper.agents.keeper` 启动独立守护进程；
   - `looper/agents/task_manager_edit.py` 强依赖 `Path(sys.executable).parent / "looper-edit"`；
   - `looper/agents/process_confinement.py` 使用 `sys.executable -I -S -c ...` 执行 macOS Seatbelt 沙箱探活。
   - **结论**：必须打包标准的 **Relocatable Python 3.11（`python-build-standalone`）+ 预装 `site-packages` 与标准 `bin/{python3,looper,loopercli,looper-edit}` 目录**，零侵入满足所有 `sys.executable` 假设。
2. **禁止重写/适配 SQLite**：
   - `looper/db/schema.sql` 达 2,793 行，含 200 个迁移脚本，深度绑定 `asyncpg`、`JSONB`、`TEXT[]/BIGINT[]` 数组约束、PL/pgSQL 函数与触发器、`GENERATED ALWAYS AS ... STORED`、`FOR UPDATE SKIP LOCKED`、`pg_advisory_lock` 以及 `pg_dump` / `pg_restore` 升级前备份校验（`looper/agents/db_backup.py`）。
   - **结论**：直接内嵌裁剪重定位后的 **PostgreSQL 17（或 18）`arm64` 最小运行集**（含 `postgres`, `initdb`, `pg_ctl`, `pg_dump`, `pg_restore`, `pg_isready`, `psql`），磁盘占用仅 ~45–60MB，压缩后 ~18–22MB。
3. **内嵌 PostgreSQL 选用 Loopback TCP + `scram-sha-256`，而非 Unix Domain Socket**：
   - macOS 的 `sockaddr_un.sun_path` 硬上限为 **104 字节**，且 `~/Library/Application Support/Looper/...` 同时包含空格（`Application Support`）与较长用户名前缀，极易触发 socket 路径截断或 URL 编码异常；
   - 使用 `listen_addresses = '127.0.0.1'`（不绑定 `0.0.0.0`，不触发 macOS 局域网防火墙弹窗）+ `unix_socket_directories = ''`（禁用 socket）+ 专属端口段（默认 `54877`，冲突自动探测 `54878..54920`）+ 首次初始化随机生成的 32 字节强密码（`scram-sha-256` 认证），天然兼容 `asyncpg`、`pg_dump`、`pg_restore`、`looper doctor` 以及 `process_confinement.py` 的 Seatbelt 端口阻断规则（`parse_database_endpoints`）。

### 2.2 系统拓扑图

```mermaid
flowchart TD
    subgraph AppBundle["Looper.app (不可变应用包)"]
        Electron["Electron Main + Tray + BaseWindow"]
        Controller["StandaloneEngineManager"]
        Bundle["Contents/Resources/runtime-bundle/<br/>python/ + postgres/ + manifest.json"]
    end

    subgraph AppSupport["~/Library/Application Support/Looper/ (用户数据根)"]
        State["engine-state.json & ops.toml (0600)"]
        Runtimes["runtimes/&lt;bundle-ver&gt;/ (版本化运行时)<br/>current -&gt; &lt;bundle-ver&gt;"]
        PGData["pgdata/ (0700)"]
        RuntimeRoot["runtime-root/ (LOOPER_RUNTIME_ROOT)<br/>server-address.json / operator-token / backups / .local"]
        Logs["logs/ (bootstrap.log / postgres.log)"]
    end

    subgraph Launchd["macOS launchd 用户级常驻服务"]
        PGAgent["com.looper.standalone.postgres<br/>127.0.0.1:54877 (scram-sha-256)"]
        ServeAgent["com.looper.standalone.serve<br/>127.0.0.1:8767 (或 18767)"]
        Keeper["looper.agents.keeper + Workers / Channels"]
    end

    Electron --> Controller
    Controller -- "首次/升级同步展开" --> Runtimes
    Bundle -. "只读来源" .-> Controller
    Controller -- "初始化/读写配置" --> State
    Controller -- "bootout/bootstrap" --> PGAgent
    Controller -- "bootout/bootstrap + drain" --> ServeAgent
    PGAgent --> PGData
    ServeAgent --> RuntimeRoot
    ServeAgent -- "asyncpg" --> PGAgent
    ServeAgent --> Keeper
    Electron -- "POST /api/sign_in_link<br/>WebContentsView" --> ServeAgent
```

### 2.3 预估包体与资源预算（Apple Silicon `arm64`）

| 组成部分 | 解压后大小 | DMG 压缩后增量 | 备注 |
|---|---:|---:|---|
| 现有 `Looper.app`（Electron 45） | ~254 MB | ~100 MB | 实测基线 |
| `python-build-standalone` 3.11（stripped） | ~45 MB | ~18 MB | 去除 test / idle / tkinter / ensurepip |
| `looper` wheel + 11 个核心运行依赖 + `web/dashboard` | ~80 MB | ~28 MB | 不含 `test` extra（pytest/playwright） |
| 裁剪重定位 PostgreSQL 17/18 + 自包含 dylib | ~50 MB | ~20 MB | 含 `postgres/initdb/pg_ctl/pg_dump/pg_restore/pg_isready/psql` |
| **合计** | **~430 MB** | **~166–195 MB** | 低于 Cursor / Docker Desktop / LM Studio |

---

## 3. 磁盘目录拓扑与 Seatbelt 隔离契约

### 3.1 为什么 `runtimes/` 和 `pgdata/` 必须与 `runtime-root/` 平级

实查 `looper/agents/process_confinement.py`（`runtime_root_read_denies`）可知，macOS Seatbelt 会对 `--runtime-root` 整棵目录树施加 `(deny file-read* (subpath <runtime_root>))` 与 `(deny file-write* (subpath <runtime_root>))`。如果把内嵌 Python 解释器放在 `runtime-root` 内部，受限子进程（包括 Seatbelt 探活 `python -I -S -c` 与受限工具）将无法读取 Python 二进制与标准库。

因此 Standalone 数据根与 `LOOPER_RUNTIME_ROOT` 必须严格分层：

```text
~/Library/Application Support/Looper/
├── engine-state.json            # 0600，Standalone 模式、托管端口、当前激活版本、退出策略
├── ops.toml                     # 0600，传给 `looper serve --config` 的 ops 配置文件
├── pg-password                  # 0600，首次 initdb 生成的 32-byte hex 密码（同步写入 ops.toml）
├── runtimes/                    # 0755，位于 runtime-root 之外，Seatbelt 可读
│   ├── 2.15.91-pg17.4-a1b2c3d4/
│   │   ├── manifest.json
│   │   ├── python/              # bin/{python3,looper,loopercli,looper-edit}, lib/python3.11/...
│   │   └── postgres/            # bin/{postgres,initdb,pg_ctl,pg_dump,pg_restore,pg_isready,psql}, lib/, share/
│   └── current -> 2.15.91-pg17.4-a1b2c3d4
├── pgdata/                      # 0700，PostgreSQL 数据集群（位于 runtime-root 之外，PG 强制要求 0700）
└── logs/
    ├── bootstrap.log            # Electron 引擎引导、同步、升级与 Shell 探测日志（滚动上限 5MB×3）
    └── postgres.log             # PostgreSQL stdout/stderr（滚动上限 10MB×3）

~/.looper-app/                   # 0700，作为 `LOOPER_RUNTIME_ROOT` 传给 `looper serve --runtime-root`
                                 # （与 `~/.looper` 隔离，且路径极短以确保 keeper Unix Socket 严格 <= 103 字节；
                                 #  若用户显式覆盖为超长路径导致 > 103 字节，引擎会自动将 keeper 降级为 "off"）
├── server-address.json
├── operator-token               # 0600
├── backups/                     # pg_dump 升级前自动备份
├── logs/serve.log
└── .local/                      # prompts, worktrees, runtime homes, keeper runs 等
```

> **LaunchAgent plist 路径**：
> - `~/Library/LaunchAgents/com.looper.standalone.postgres.plist`（权限 `0600`）
> - `~/Library/LaunchAgents/com.looper.standalone.serve.plist`（权限 `0600`）
>
> 标签刻意与 CLI 默认 `com.looper.serve` 区分，避免 `looper service uninstall` 或 CLI 重装误操作 Standalone 服务。

### 3.2 `ops.toml` 自动生成模板

```toml
# Managed by Looper Desktop Standalone — edit with care.
[database]
url = "postgresql://looper:<generated_32byte_hex>@127.0.0.1:54877/looper"

[server]
host = "127.0.0.1"
port = 8767  # 若与已有外部 ~/.looper 冲突且用户选独立引擎，自动分配 18767..18799

[backup]
pg_dump = "/Users/<user>/Library/Application Support/Looper/runtimes/current/postgres/bin/pg_dump"

[agent_host]
keeper = "on"
```

说明：
- `backup.pg_dump` 显式指向 `runtimes/current/postgres/bin/pg_dump`，其同目录即含 `pg_restore`，确保 `looper/agents/db_backup.py` 的升级前自动备份与 `pg_restore --list` 校验开箱全绿；
- `[runtime].keeper = "on"` 保证热升级期间活跃的 Worker/Planner 子进程由 `keeper` 托管存活。

---

## 4. 构建与打包流水线设计

### 4.1 构建脚本：`scripts/build-standalone-runtime.py`

新增独立构建脚本，负责产出 `desktop/build/runtime-bundle/`（不提交 Git，加入 `desktop/.gitignore`），并在 `desktop/electron-builder.yml` 中作为 `extraResources` 打入 `Looper.app/Contents/Resources/runtime-bundle/`。

构建分 5 个确定性阶段：

1. **阶段 1：准备 Relocatable Python（`arm64`）**
   - 下载并校验 SHA-256 锁定的 `python-build-standalone`（`cpython-3.11.*-aarch64-apple-darwin-install_only_stripped.tar.gz`，版本与 SHA-256 钉死在 `desktop/scripts/standalone-pins.json`，支持本地缓存目录 `LOOPER_STANDALONE_CACHE_DIR` 加速重复构建）；
   - 清理 `lib/python3.11/{test,tkinter,turtledemo,idlelib,ensurepip}`、`include/` 等非运行时内容。
2. **阶段 2：构建并安装 Looper 后端与前端资产**
   - 前置校验 `looper/web/dashboard/` 与 `web/src/` 指纹一致（若过期则自动运行 `npm --prefix web run build && bash scripts/stage-dashboard.sh`）；
   - 构建纯 wheel（复用 `pyproject.toml` 配置，确保 `components.toml` 中的 runner 软链被解引用打入 wheel）；
   - 用 `uv pip install --python <bundle>/python/bin/python3 --no-compile`（或后置 `compileall` 提速冷启动）仅安装主依赖（严禁安装 `test` extra）；
   - 重写 `python/bin/{looper,loopercli,looper-edit}` 为轻量 POSIX `#!/bin/sh` 相对路径入口：
     ```sh
     #!/bin/sh
     SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
     exec "$SCRIPT_DIR/python3" -m looper.cli "$@"
     ```
     （`loopercli` 对应 `looper.loopercli`，`looper-edit` 对应 `looper.file_edit`）。此举彻底消除绝对路径 shebang 不可移动问题，且子进程内 `sys.executable` 精确指向 `<runtime>/python/bin/python3`。
3. **阶段 3：准备并重定位裁剪版 PostgreSQL（`arm64`）**
   - 来源二选一（由 `standalone-pins.json` 锁定版本与 SHA-256）：
     - **推荐**：直接拉取官方/开源可复现的 macOS `arm64` relocatable PostgreSQL 发行包（如 `Postgres.app` 对应版本的 `Contents/Versions/<major>` 二进制提取，或 CI 从官方源码固定参数编译后缓存为构建产物）；
     - 本地开发兜底：允许通过 `--pg-prefix /opt/homebrew/opt/postgresql@17` 从本机拷贝并执行统一重定位。
   - **白名单裁剪**：仅保留：
     - `bin/{postgres,initdb,pg_ctl,pg_dump,pg_restore,pg_isready,psql}`
     - `lib/libpq*.dylib` 及运行必需依赖库（`libssl`, `libcrypto`, `libicu*`, `libzstd`, `liblz4`, `libxml2` 等）
     - `lib/postgresql/` 中核心扩展 `.so`（含 `plpgsql.so`、`dict_snowball.so`、`utf8_and_*.so` 等字符集与全文检索必需模块）
     - `share/postgresql/`（`postgres.bki`, `tsearch_data/`, `timezone/`, `timezonesets/`, `*.conf.sample`）
   - **全量 `install_name_tool` 重定位**：递归扫描 `postgres/bin/*`、`postgres/lib/*.dylib`、`postgres/lib/postgresql/*.so`，将所有非系统路径（非 `/usr/lib/` 且非 `/System/Library/`）依赖库复制进 `postgres/lib/` 并改写为 `@loader_path/../lib/<name>`（`lib/postgresql/*.so` 改写为 `@loader_path/../../lib/<name>`），同步修正 `LC_ID_DYLIB`。
4. **阶段 4：静态自包含审计（构建门禁，不通过即失败）**
   - 扫描 `runtime-bundle/` 内每一个 Mach-O 文件（含 Python C 扩展 `asyncpg`、`cryptography` 与 PG 所有二进制/库），运行 `otool -L`：
     - 凡出现指向 `/opt/homebrew`、`/usr/local`、`/Users/`、`@rpath` 未解析项的引用，立即报错终止构建；
     - 校验架构全为 `arm64`（`lipo -archs`）；
   - 执行一次离线沙箱烟雾检验：将 `runtime-bundle/` 复制到随机临时目录（含空格路径 `/tmp/looper space test/`），以最小环境变量 `env -i HOME=... PATH=/usr/bin:/bin` 验证：
     - `python/bin/looper --version` 成功；
     - `python/bin/looper-edit --help` 成功；
     - `postgres/bin/initdb` + `pg_ctl start` + `pg_isready` + `pg_dump --version` + `pg_restore --version` + `pg_ctl stop` 全部成功。
5. **阶段 5：生成 `manifest.json` 并压缩归档**
   - 生成 `runtime-bundle/manifest.json`：
     ```json
     {
       "schemaVersion": 1,
       "bundleId": "2.15.91-pg17.4-a1b2c3d4",
       "looperVersion": "2.15.91",
       "pythonVersion": "3.11.11",
       "postgresVersion": "17.4",
       "postgresMajor": 17,
       "arch": "arm64",
       "builtAt": "2026-12-18T00:00:00Z",
       "archiveSha256": "..."
     }
     ```
   - 注意打包方式取舍：直接以目录形式放入 `extraResources`（Electron 打包 DMG 时本身会做 HFS+/APFS zlib/lzma 整包压缩），**好处是 `codesign` 与 Apple Notarization 可直接扫描并逐一验证所有嵌套 Mach-O 二进制**（若把二进制藏在 `.tar.gz` 压缩包内，Apple 公证要么报未签名归档异常，要么解压后丢失 Gatekeeper 校验上下文）。

### 4.2 `desktop/electron-builder.yml` 改动规划

- 支持通过参数/配置切换薄壳与 Standalone 构建（或 Standalone 成为 `release-macos.sh` 默认模式，保留 `--thin` 开关）：
  ```yaml
  extraResources:
    - from: build/runtime-bundle
      to: runtime-bundle
      filter:
        - "**/*"
  ```
- 新增 `beforePack` / `afterPack` 钩子：在签名阶段前按自底向上顺序对 `Contents/Resources/runtime-bundle/` 下所有 Mach-O 文件执行规范签名（见第 7 节）。

---

## 5. Desktop 引擎控制面与状态机设计

### 5.1 新增核心模块（`desktop/src/core/`）

所有核心逻辑放在无 Electron UI 依赖的纯 TypeScript 模块中，全部可由 Vitest 注入 mock（`fs` / `execFile` / `net`）完整单测：

| 模块文件 | 职责 |
|---|---|
| `desktop/src/core/standalone-paths.ts` | 统一计算 `~/Library/Application Support/Looper/` 下所有子路径、`manifest.json` 读写、版本目录枚举与安全权限（`0700`/`0600`）校验 |
| `desktop/src/core/shell-env.ts` | 登录 Shell 环境变量捕获（`$SHELL -ilc 'env -0'`，3s 超时 + `STDIN=ignore` + 白名单过滤 + 静态回退 PATH） |
| `desktop/src/core/standalone-state.ts` | 持久化 `engine-state.json`（原子写 `tmp + rename`，权限 `0600`） |
| `desktop/src/core/standalone-pg.ts` | 内嵌 PostgreSQL 生命周期：`initdb`、配置 `postgresql.auto.conf` + `pg_hba.conf`（`scram-sha-256`）、脏 `postmaster.pid` 检测与清理、`launchd` plist 生成、健康探测（`pg_isready`）与优雅停止 |
| `desktop/src/core/standalone-engine.ts` | 总编排状态机：共存探测 → `syncRuntime` → `ensurePostgres` → `ensureOpsConfig` → `ensureLooperServe` → 热升级切换 → GC 旧版本 → CLI 软链安装 → 脱敏诊断包打包 |

### 5.2 数据结构：`engine-state.json`

```ts
export type EngineMode = "unconfigured" | "standalone" | "external_local";
export type AppQuitPolicy = "ask" | "keep_running" | "stop_engine";

export interface StandaloneEngineState {
  version: 1;
  mode: EngineMode;
  activeBundleId: string | null;
  pgPort: number;               // 默认 54877，冲突自动顺延 54878..54920
  httpPort: number;             // 默认 8767，独立引擎避让外部服务时 18767..18799
  quitPolicy: AppQuitPolicy;    // 默认 "ask"
  cliSymlinksInstalled: boolean;
  lastBootAt: string | null;
  lastError: {
    stage: EngineStage;
    code: string;
    message: string;
    at: string;
  } | null;
}

export type EngineStage =
  | "idle"
  | "probing_existing"
  | "awaiting_mode_choice"
  | "syncing_runtime"
  | "initializing_pg"
  | "starting_pg"
  | "writing_ops_config"
  | "starting_serve"
  | "upgrading_serve"
  | "ready"
  | "stopping"
  | "stopped"
  | "failed";
```

### 5.3 首次启动与共存判定流程

```mermaid
stateDiagram-v2
    [*] --> ReadState: App 启动
    ReadState --> StandaloneBoot: mode == "standalone"
    ReadState --> ExternalAttach: mode == "external_local"
    ReadState --> ProbeExisting: mode == "unconfigured"

    ProbeExisting --> DetectResult: 检查 ~/.looper/server-address.json<br/>并探测健康端点 (timeout 800ms)
    DetectResult --> StandaloneBoot: 未发现运行中的外部 ~/.looper<br/>自动进入 Standalone (默认 8767)
    DetectResult --> AskUserChoice: 发现本机已有外部 Looper 服务
    AskUserChoice --> ExternalAttach: 用户选「接入现有服务」<br/>保存 mode=external_local
    AskUserChoice --> StandaloneBoot: 用户选「启用独立引擎」<br/>分配避让端口 18767+，保存 mode=standalone

    StandaloneBoot --> SyncRuntime: 对比 bundleId vs runtimes/current
    SyncRuntime --> EnsurePG: 同步/硬链接展开到 runtimes/<ver>/
    EnsurePG --> EnsureOps: initdb(如需) + 启动/校验 PG
    EnsureOps --> EnsureServe: 生成/更新 ops.toml + plist
    EnsureServe --> Ready: 轮询 /api/sign_in_link 就绪 (<=30s)
    Ready --> [*]: 自动登录进入工作台
```

**关键边界说明**：
- **若用户选了 `external_local`**，以后随时可在 Desktop 设置/菜单栏一键切换为 `standalone`（反之亦然），且 `ServerStore` 中始终保留远端配对实例的能力不变。
- **如果 `~/.looper` 目录存在但服务未运行**（例如用户曾试用过 CLI 已卸载或停服）：探测 HTTP 不可达后，仍提示一次轻决策（“检测到历史 `~/.looper` 配置但服务未运行：启动全新独立引擎 / 启动原有 CLI 服务”），避免静默丢弃老用户历史数据认知。
- **`resolveRuntimeRoot()` 适配**：`desktop/src/core/local-auth.ts` 需由原先硬编码 `~/.looper` 升级为接受动态 `activeLocalRuntimeRoot`：
  - `mode === "standalone"` → `~/Library/Application Support/Looper/runtime-root`
  - `mode === "external_local"` → `LOOPER_RUNTIME_ROOT || ~/.looper`
  - 这样现有零密码登录（`discoverLocalServerUrl`、`readOperatorToken`、`requestLocalSignInUrl`）与 `resolveServeLogPath` 几乎零改动即可无缝复用。

### 5.4 `syncRuntime()` 原子同步策略

为了防止 `.app` 覆盖升级破坏正在运行的后端进程：
1. 读取 `.app/Contents/Resources/runtime-bundle/manifest.json` 拿到 `bundleId`；
2. 若 `runtimes/<bundleId>/.complete` 存在且 `runtimes/current` 已指向它 → **O(1) 跳过**；
3. 否则创建临时目录 `runtimes/.staging-<bundleId>-<pid>/`：
   - 同卷（APFS）优先用 `cp -cR`（APFS Copy-on-Write 克隆，实测 170MB 仅耗时 **< 150ms** 且几乎零额外磁盘占用）；跨卷回退普通递归拷贝；
   - 写入 `.complete` 标记 → `fs.renameSync` 原子落位为 `runtimes/<bundleId>/`；
   - 不立即覆盖 `runtimes/current`，待步骤 6.2 热升级流程完成并确认新版本健康后再原子切换软链 `current -> <bundleId>`，并异步清理保留最近 2 个版本之外的旧目录。

### 5.5 登录 Shell 环境捕获（`shell-env.ts`）

- 仅在启动或重建 `com.looper.standalone.serve.plist` 时执行一次，结果缓存在内存并仅把白名单键写入 plist（权限 `0600`）：
  - 命令：`execFile(userShell, ["-ilc", "env -0"], { timeout: 3000, stdio: ["ignore", "pipe", "ignore"] })`（`userShell` 限制在 `/bin/zsh`, `/bin/bash`, `/opt/homebrew/bin/fish` 等合法 login shell，缺省 `/bin/zsh`）。
  - 白名单：`PATH`、`LANG`、`LC_*`、`TZ`、`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY`（含小写）、`SSL_CERT_FILE`/`NODE_EXTRA_CA_CERTS`、`SSH_AUTH_SOCK`、`HOME`、`USER`、`SHELL`。
  - 前置拼入 `<active_runtime>/python/bin` 与 `<active_runtime>/postgres/bin` 到 `PATH` 尾部作为保底，确保用户自己的 `git`/`claude`/`codex`/`node` 优先，同时内嵌工具始终可达。
  - 若 Shell 探测超时或失败（例如用户 `.zshrc` 阻塞）：记录 `WARN` 到 `bootstrap.log`，静默降级为安全合成 `PATH`（`~/.local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`），**绝不阻塞启动**。

---

## 6. 后台常驻、退出语义与无中断热升级

### 6.1 双 LaunchAgent 托管模型

复刻 `looper/agents/service.py` 经过线上验证的 macOS `launchd` 最佳实践（`launchctl bootout` + 轮询退出 + `launchctl bootstrap gui/<uid>`，不用 `kickstart -k` 以免复用过期代码签名状态）：

1. **`com.looper.standalone.postgres.plist`**
   - `ProgramArguments`: `["<runtime>/postgres/bin/postgres", "-D", "<appSupport>/pgdata"]`
   - `KeepAlive`: `{ "SuccessfulExit": false }`（异常崩溃自动拉起，优雅 `pg_ctl stop` 后不自动重启）
   - `RunAtLoad`: 可配置（与 `serve` 的开机自启开关联动，默认开启或跟随用户偏好）
   - `StandardOutPath` / `StandardErrorPath`: `<appSupport>/logs/postgres.log`
   - `ProcessType`: `Background`
2. **`com.looper.standalone.serve.plist`**
   - `ProgramArguments`: `["<runtime>/python/bin/looper", "serve", "--config", "<appSupport>/ops.toml", "--runtime-root", "<appSupport>/runtime-root"]`
   - `KeepAlive`: `{ "SuccessfulExit": false }`
   - `StandardOutPath` / `StandardErrorPath`: `<appSupport>/runtime-root/logs/serve.log`
   - `EnvironmentVariables`: 捕获的最小白名单环境（`0600` 权限保护）

**为什么拆成两个独立 LaunchAgent 而非让 `looper serve` 直接 `fork` PG？**
- 升级 `looper serve`（重启 Python 进程）时 **PostgreSQL 无需重启**，热升级耗时从秒级压至亚秒级；
- `looper serve` 崩溃重启不导致数据库异常断连与 WAL 恢复；
- `launchd` 对两个进程独立监控与自愈，职责边界清晰。

### 6.2 升级 `Looper.app` 时的无中断热升级流程

当用户拖入新版 `Looper.app` 并打开时：
1. `StandaloneEngineManager` 检测到 `appBundleId !== state.activeBundleId`；
2. APFS 克隆同步新运行时至 `runtimes/<newBundleId>/`（此时旧版 `looper serve` 与 `keeper` 仍安全运行在 `runtimes/<oldBundleId>/` 下，**零文件撕裂**）；
3. **PG 版本检查**：
   - 若 `new.postgresMajor === currentPgMajor`（常规小版本升级）：PG 保持运行不中断，或仅在补丁版本变化时择机优雅重启；
   - 若 `new.postgresMajor > currentPgMajor`（未来跨主版本）：弹窗提示升级数据库，自动使用旧版 `pg_dump` 备份至 `backups/pre-pg-upgrade-*.dump` → 切目录初始化新 `pgdata` → `pg_restore` 导入 → 校验表数通过后切流（失败一键回滚旧 `pgdata`）。
4. **Serve 优雅热切**：
   - 校验 `ops.toml` 的 `backup.pg_dump` 指向即将生效的 `runtimes/current`（在重启前切换软链 `current -> <newBundleId>`，并在 plist 里固定指向 `<newBundleId>` 绝对路径，确保旧进程不受影响）；
   - 触发旧版 `looper serve` 优雅 drain（复用 `looper service restart` / SIGTERM 优雅关闭 + `keeper` 保活协议，见 [docs/architecture/rfcs/hot-upgrade-v0.zh-CN.md](hot-upgrade-v0.zh-CN.md)）；
   - 重写 `com.looper.standalone.serve.plist` 指向 `runtimes/<newBundleId>/python/bin/looper`，执行 `launchctl bootout` → 等待退出 → `launchctl bootstrap`；
   - 新版 `looper serve` 启动时自动执行 `pg_dump` 迁移前备份 → 运行新增 DB migrations → 自动接管（adopt）存活中的 `keeper` 与运行中 Worker；
   - 新服务健康就绪后，更新 `engine-state.json.activeBundleId = newBundleId` 并异步清理 2 个版本之前的旧目录。

### 6.3 窗口关闭与 `Cmd+Q` 退出策略

- **点击红灯关闭窗口**：仅隐藏 `BaseWindow`，菜单栏 Tray 与后台引擎继续运行（与现有行为完全一致）。
- **`Cmd+Q` 或菜单栏点击「退出 Looper」**：
  - 若 `mode === "external_local"`：直接退出桌面壳，不动外部服务；
  - 若 `mode === "standalone"`：
    - 查询当前状态（是否有运行中任务 / 活跃渠道 / 已启用的 Schedule）；
    - 若 `quitPolicy === "ask"`（默认）：弹出原生对话框，提供 3 个选项 + 复选框「记住我的选择（可在设置中修改）」：
      1. **仅退出桌面界面（推荐）**：关闭 Electron 释放内存，后台 Agent 引擎继续运行；
      2. **停止引擎并完全退出**：优雅停止 `serve`（含活跃任务告警提示）→ `pg_ctl stop -m fast` → 退出 App；
      3. **取消**。
    - 菜单栏始终提供独立菜单项：**「重启 Looper 引擎」** 与 **「停止 Looper 引擎」**，让用户随时拥有完全掌控权。

---

## 7. 安全边界、代码签名与 Apple 公证

### 7.1 数据与凭证安全

- **PostgreSQL 鉴权**：首次 `initdb` 生成 32 字节密码（`crypto.randomBytes(32).toString("hex")`），`pg_hba.conf` 仅放行 `host all looper 127.0.0.1/32 scram-sha-256`（拒绝 `trust`、拒绝非 loopback、拒绝其他本地用户无密连入）。
- **文件权限硬约束**：`pgdata/` 严格 `0700`；`ops.toml`、`pg-password`、`engine-state.json`、`operator-token` 及两份 `LaunchAgent` plist 全部严格 `0600`；`runtime-root/` 严格 `0700`。
- **零密码登录链安全不变**：`operator-token` 仅停留在 Electron 主进程内存，绝不暴露给任何 Renderer JS。
- **Worker 进程隔离不变**：`looper/agents/process_confinement.py` 自动从 `ops.toml` 解析 `127.0.0.1:<pgPort>` 并在 macOS Seatbelt profile 中禁止 Worker 直连数据库端口与读取 `runtime-root/`。

### 7.2 嵌套二进制签名与 Apple Notarization

Apple Notarization 要求 `.app` 内所有可执行文件、`.dylib`、`.so` 全部启用 Hardened Runtime + 安全时间戳。打包脚本（扩展 `desktop/scripts/release-macos.sh` 及新增 `desktop/scripts/sign-standalone-runtime.mjs`）执行顺序如下：

1. **分类 Entitlements**：
   - 主应用与 Electron Helper：继续使用 `desktop/build/entitlements.mac.plist`；
   - 新增 `desktop/build/entitlements.runtime.plist`（用于内嵌 Python 与 PostgreSQL 二进制）：
     ```xml
     <?xml version="1.0" encoding="UTF-8"?>
     <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
     <plist version="1.0">
     <dict>
       <key>com.apple.security.cs.allow-jit</key><true/>
       <key>com.apple.security.cs.allow-unsigned-executable-memory</key><true/>
       <key>com.apple.security.cs.disable-library-validation</key><true/>
     </dict>
     </plist>
     ```
2. **自底向上签名顺序**（当配置了 `LOOPER_MAC_SIGN_IDENTITY` / `CSC_NAME` / `CSC_LINK` 时自动执行，未配置则跳过保持本地未签名快速构建）：
   - 先签 `runtime-bundle/` 中所有 `.dylib` 与 `.so`；
   - 再签 `runtime-bundle/postgres/bin/*` 与 `runtime-bundle/python/bin/python3*` 等全部 Mach-O 可执行文件；
   - 最后由 `electron-builder` 签 Electron Frameworks / Helpers 与顶层 `Looper.app`；
   - `afterSign` 钩子（`desktop/scripts/notarize.mjs`）先运行 `codesign --verify --deep --strict`（校验失败直接中止，不浪费公证等待时间），再提交 `xcrun notarytool submit --wait` 并 `stapler staple`。

### 7.3 CLI 桥接（可选安装）

在菜单栏「工具 → 安装命令行工具（`looper` / `loopercli`）」提供一键操作：
- 在 `~/.local/bin/` 下创建符号链接（先检测已有文件：若存在非 Looper Standalone 管理的同名二进制，二次确认覆盖或取消，不静默破坏已有 CLI）；
- 同时提供快捷命令提示，将 `LOOPER_RUNTIME_ROOT="$HOME/Library/Application Support/Looper/runtime-root"` 写入 `~/.looper-standalone-env` 或通过 wrapper 自动识别 Standalone 活跃配置，确保终端里执行 `loopercli` 默认直连当前 Standalone 实例。

---

## 8. 受影响的用户入口矩阵

| 入口 | 是否需要变更 | 变更说明 |
|---|---|---|
| **macOS Desktop (`desktop/`)** | **核心变更** | 新增 `StandaloneEngineManager` 引擎托管模块、启动进度页（替换冷启动空白期）、首次共存选择引导弹窗、菜单栏 Engine 状态子菜单（PG/Core 状态、重启/停止、安装 CLI、导出诊断包）、`Cmd+Q` 退出策略弹窗 |
| **Web 工作台 (`web/`)** | **无需改造** | Standalone 后端依然完整提供内置 `looper/web/dashboard` 与同源 `/api/v1/*`；既有 `window.looperDesktop` 桥接继续通过 `isLocalServer === true` 生效 |
| **Python 后端 (`looper/`)** | **极小/零侵入** | 无需改动核心架构；仅验证 `looper serve`、`db_backup.py`、`process_confinement.py` 在含空格路径（`Application Support`）与自定义 `--runtime-root` / `--config` 下的完整行为（如发现路径引用未转义的 bug 顺手补齐并加单测） |
| **CLI (`looper` / `loopercli`)** | **零破坏兼容** | 独立 `~/.looper` CLI 安装完全不受影响；Standalone 可选向 `~/.local/bin/` 安装桥接命令 |
| **Telegram / Lark / iOS / Relay** | **零改造** | 由内嵌 `looper serve` 原生承载；配合后台常驻策略，关闭桌面窗口后渠道与移动端远端访问持续在线 |

---

## 9. 异常兜底与可观测性设计

### 9.1 典型故障与自动自愈策略

| 故障场景 | 检测方式 | 自动自愈 / 用户兜底 |
|---|---|---|
| **异常断电遗留脏 `postmaster.pid`** | 读取 `pgdata/postmaster.pid` 第 1 行 PID，`kill(pid, 0)` 探测 + `ps -p <pid> -o comm=` 核验是否为 `postgres` | 确认进程已死（或 PID 被非 postgres 进程复用）后安全删除 `postmaster.pid` 并重启 PG；若进程仍存活且属 `postgres`，先执行 `pg_isready` 尝试接管 |
| **PG 或 HTTP 端口已被占用** | 启动前对目标端口执行 `net.createServer().listen(port, "127.0.0.1")` 探活 | 首次初始化自动在预留区间顺延找可用端口并写入 `ops.toml`；若已初始化后重启发现端口被陌生进程抢占，在启动失败页明确展示占用进程名与 PID，提供「一键换端口重启」按钮 |
| **数据库迁移失败** | `looper serve` 启动退出码非 0 且 `serve.log` 含 migration 错误 | 因每次 schema 变更前 `looper serve` 已调用内嵌 `pg_dump` 完成备份，UI 展示明确错误摘要 + 备份文件路径 + 「查看日志 / 导出诊断包」按钮，不无限死循环重试（最多重试 2 次后转入 `failed` 态） |
| **磁盘空间不足** | 启动同步前检查目标卷可用空间（要求 `>= 1GB`） | 不足时提前中止并友好提示释放磁盘空间，避免写坏 `pgdata` WAL |
| **App 所在路径含只读卷（直接从 DMG 内双击运行）** | 检测 `process.execPath` 位于 `/Volumes/` 或 App Translocation 随机只读路径（`/private/var/folders/.../AppTranslocation/`） | 启动前弹出原生提示「请先将 Looper 拖入 `/Applications` 文件夹后再运行」，一键打开 `/Applications`（即使被 Translocation，也因 Runtime 同步到 `~/Library/Application Support/Looper/runtimes/` 而不会写只读卷，但仍应引导移入 `/Applications` 以保持稳定权限与图标关联） |

### 9.2 可观测性与一键诊断

1. **启动引导态可视化**：复用/升级现有 `offline.html` 为 `bootstrap.html`，实时展示阶段进度（`同步运行时 → 启动数据库 → 启动 Looper 引擎 → 自动登录`）、已耗时、及出错时的可操作按钮（重试 / 切换为接入外部服务 / 查看日志 / 导出诊断包）。
2. **菜单栏 Engine 状态面板**：
   - 实时显示 `Engine: Standalone (v2.15.91)`、`PostgreSQL: Healthy (127.0.0.1:54877)`、`Backend: Running (127.0.0.1:8767)`；
   - 展示引擎后台常驻状态与快捷键操作（重启引擎、停止引擎、打开数据目录、安装命令行工具）。
3. **一键脱敏诊断包（`Export Diagnostics…`）**：
   - 自动打包 `bootstrap.log`、`postgres.log`、`serve.log` 末尾 2000 行、`manifest.json`、脱敏后的 `engine-state.json`、`ops.toml`（自动正则抹除数据库密码与任何 `token`/`key`/`secret` 字段）以及 `looper doctor --json` 输出为 `.zip`，落到桌面或用户指定位置。

---

## 10. 验收测试矩阵与分阶段交付计划

### 10.1 测试与验证矩阵

| 层级 | 测试对象 | 验证方式与通过标准 |
|---|---|---|
| **L1 单元测试（Vitest）** | `standalone-paths`, `shell-env`, `standalone-state`, `standalone-pg`, `standalone-engine` | 覆盖：共存 3 分支决策、端口冲突顺延、APFS 同步幂等与失败回滚、脏 `postmaster.pid` 清理、Shell 超时降级、`Cmd+Q` 三种策略、诊断包密钥脱敏 |
| **L2 后端路径边界测试（pytest）** | `looper/ops_config.py`, `looper/agents/db_backup.py`, `looper/agents/process_confinement.py` | 验证含空格 `runtime_root` 与 `ops.toml` 路径、内嵌 `pg_dump` + `pg_restore` 备份校验、Seatbelt 正确阻断自定义 PG 端口且放行平级 `runtimes/` 目录读取 |
| **L3 构建产物静态门禁** | `scripts/build-standalone-runtime.py` | 100% Mach-O `otool -L` 无宿主机路径泄漏、100% `arm64` 架构、含空格临时路径 + `env -i` 离线 `initdb`/`pg_ctl`/`looper`/`looper-edit` 全通过 |
| **L4 真机无依赖活体冒烟** | `release/mac-arm64/Looper.app` + DMG | 1. 本机模拟“无 Homebrew/无外部 PG”干净环境（`env -i PATH=/usr/bin:/bin` + 临时 `HOME`）启动 `Looper.app --standalone-smoke-test`：冷启动 < 8s、`pg_isready` 通过、`/api/sign_in_link` 自动登录、`POST /api/v1/system/overview` 返回 200、`looper doctor` 关键项 OK；<br>2. 覆盖升级测试：用新 `bundleId` 触发热升级，验证 `runtimes/<new>` 切换成功、旧版本自动 GC、数据库数据完整保留；<br>3. 退出策略测试：「仅退出界面」后后台进程存活；「完全停止」后 `serve` 与 `postgres` 均 0 残留进程 |
| **L5 签名公证验证（配置凭据时）** | Signed DMG / ZIP | `codesign --verify --deep --strict`、`spctl --assess --type exec -v`、`xcrun stapler validate` 全绿 |

### 10.2 分阶段实施计划（每阶段独立可评审 PR）

- **Phase 1（后端打包基建 & 路径边界修复）**：
  - 实现 `scripts/build-standalone-runtime.py`、`desktop/scripts/standalone-pins.json` 与 `otool -L` 静态审计；
  - 补充后端对含空格路径（`Application Support`）与平级 `runtimes/` 在 Seatbelt / `db_backup` 下的回归测试（按需修复任何边界问题）。
- **Phase 2（Desktop 引擎编排与核心生命周期）**：
  - 实现 `desktop/src/core/standalone-{paths,state,pg,engine}.ts` 与 `shell-env.ts` + 完整 Vitest 单测；
  - 适配 `local-auth.ts` 动态 `runtimeRoot`，接入 `main.ts` 启动流程、共存引导弹窗、`bootstrap.html` 进度页与 `Cmd+Q` 退出策略弹窗；
  - 打通 `desktop/scripts/release-macos.sh` Standalone DMG 打包并在本机做隔离 `HOME` 活体冒烟。
- **Phase 3（热升级、CLI 桥接、诊断与嵌套签名公证）**：
  - 实现版本化 Runtime 热升级衔接 `keeper` 接管与旧版本 GC；
  - 菜单栏 Engine 状态子菜单、CLI 软链一键安装、脱敏诊断包导出；
  - 补齐 `desktop/scripts/sign-standalone-runtime.mjs` 与 `entitlements.runtime.plist`，接入 `afterPack` / `notarize.mjs` 完整签名公证链路。

---

## 11. 遗留确认项

本 ERD 中以下细节已按最佳工程默认值给出方案，如无异议将直接按此进入 Phase 1 实施：

1. **内嵌 PostgreSQL 主版本**：建议锁定 **PostgreSQL 17**（生态最成熟，且 `Postgres.app` 与主流 CI 镜像均有稳定 `arm64` 归档，兼容当前所有 200 个迁移）；若希望与你本机 Homebrew 的 `postgresql@18` 完全一致，也可直接锁定 **PostgreSQL 18**。
2. **默认开机自启行为**：首次以 Standalone 模式初始化完成后，两份 `LaunchAgent` 默认设置 `RunAtLoad = true`（开机后后台静默就绪，保证 Lark/Telegram/定时任务不掉线），并在菜单栏提供「开机自启引擎」开关可随时关闭。
