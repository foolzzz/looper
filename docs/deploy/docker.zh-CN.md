# 用 Docker Compose 部署 Looper

## 安装

准备 Docker Engine 和 Compose v2 插件。在 Looper 仓库根目录创建两份不同的密码。Compose 将密码文件挂进容器，PostgreSQL 和 UID 10001 都需要读取相应文件。请限制宿主机上密码目录的访问权限。

```sh
mkdir -m 700 docker/secrets
openssl rand -hex 32 > docker/secrets/postgres_admin_password
openssl rand -hex 32 > docker/secrets/looper_db_password
chmod 0444 docker/secrets/postgres_admin_password docker/secrets/looper_db_password
docker compose up -d --wait
docker compose ps
```

首次启动会从本地源码构建 Looper 镜像。PostgreSQL 初始化命名卷（`database`）并创建数据库，由专用的非超级用户持有。Looper 启动时自动建表和迁移，无需另跑初始化命令。数据库端口只供容器网络访问。Looper 使用命名卷 `runtime`（`/var/lib/looper`）存放运行状态，使用命名卷 `agent-clis`（`/var/lib/looper-agent-clis`）存放首次启动下载的 CLI，宿主机访问地址默认为 http://127.0.0.1:8767。需要调整宿主端口、时区、密码目录或首次启动 CLI 下载开关时，将 `.env.example` 复制为 `.env` 后修改。请勿将真实配置和密码提交到 Git 或加入镜像。各条日程仍按各自设置的时区运行。

使用已加载到本机的镜像时，把 `LOOPER_IMAGE` 改为对应镜像引用，并设置 `LOOPER_PULL_POLICY=never`。一组数据库和运行卷只运行一个 Looper 实例。需要持久保存项目文件时，使用独立卷或限定范围的挂载，并给 UID/GID 10001 分配权限。如需远程访问，请用 HTTPS 反向代理，在运行卷的 `ops/server.toml` 中设置 `[server]` 下的 `public_url`、允许的主机名及可信代理，并保留登录认证。运维文件中的值优先于环境变量提供的默认值。

## 首次登录与 API 访问

打开 http://127.0.0.1:8767/login，端口按实际配置替换。在可信终端查看系统生成的用户名和密码，然后在浏览器登录。

```sh
docker compose exec looper looper auth show-password --runtime-root /var/lib/looper
docker compose exec looper looper auth set-password --runtime-root /var/lib/looper --user YOUR_USERNAME
```

第二条命令会提示输入新密码，修改成功后删除首装明文。日志只记录读取方式。从 Looper 容器内直连回环地址时，可以用操作者 token 作为 Bearer 凭证。通过宿主映射端口进行日常集成时，请使用权限限定的客户端 token。

```sh
docker compose exec looper cat /var/lib/looper/operator-token
```

如果复用了已有 token、却没有有效登录密码的运行卷，Looper 无法监听容器的非回环地址。先在同一 Compose 项目使用一次性容器生成密码，再启动服务。

```sh
docker compose run --rm --no-deps --entrypoint looper looper auth set-password --generate --runtime-root /var/lib/looper
docker compose up -d --wait looper
```

## 配置运行时

在**设置 → LLM Providers** 中添加 API key 账号，设置端点协议、URL 和模型，在同一页面录入密钥。到**设置 → Agent Profiles** 创建使用该模型的 **API** 运行时配置，再在**设置 → 角色**或项目的配置页给对应角色分配它。API key 保存在 Provider 配置中。对于基础镜像内置或首次启动下载的 OAuth CLI（参见[镜像里的 Agent CLI](#镜像里的-agent-cli)）以及派生镜像中的 OAuth CLI，以 UID 10001 在容器内登录，并将对应登录目录挂载到可写持久卷（或为 `/home/looper` 挂载可写持久卷）。切勿挂载宿主机 HOME、宿主凭证目录或宿主钥匙串。

没有 Provider 账号时，可以先构建本地镜像，再运行隔离冒烟验收。它使用替身 Planner、Worker、单独的数据库和模拟 Telegram 收件端。两处镜像参数都可使用同一个本地镜像。

```sh
docker compose build looper
docker/acceptance/upgrade.sh --previous-image looper:local --candidate-image looper:local
```

## 镜像里的 Agent CLI

镜像预装了 `codex`、`dsh`（附带 Node.js）和 `grok`。预装与首次启动下载的各 CLI 版本均固定记录在 `docker/agent-clis.json` 中（构建时复制到镜像内的 `/usr/share/looper/agent-clis.json`）。

本镜像不包含 Claude Code 和 agy。容器首次启动时从各自的官方渠道下载到持久卷；这两个工具受各自许可条款约束，由运行容器的操作者接受。设置 LOOPER_INSTALL_CLAUDE_CODE=0 或 LOOPER_INSTALL_AGY=0 可分别跳过下载。

Compose 将命名持久卷 `agent-clis` 挂载到 `/var/lib/looper-agent-clis`（独立于挂载在 `/var/lib/looper` 的 `runtime` 卷），镜像已将 `/var/lib/looper-agent-clis/bin` 加入 `PATH`。容器启动时（Compose 下由 `docker/compose/start.py` 调用，直接运行镜像时由 `/usr/local/bin/looper-container-entrypoint` 调用），安装器会将启用的首次启动 CLI 下载到 `/var/lib/looper-agent-clis/bin`，并在 `/var/lib/looper-agent-clis/state.json` 记录状态；后续启动容器时会直接复用已安装的二进制文件，不再重复下载。`.env.example`、`compose.yaml` 和镜像中 `LOOPER_INSTALL_CLAUDE_CODE` 与 `LOOPER_INSTALL_AGY` 默认均为 `1`；将 `.env.example` 复制为 `.env` 后把对应变量设为 `0`（或通过容器环境变量传入），即可跳过下载。

如果容器离线启动、下载失败（包括校验和不匹配）或已跳过下载，Looper 仍会正常启动。Looper 会读取 `/var/lib/looper-agent-clis/state.json`，将受影响的运行时显示为不可用，并给出原因和手动安装命令。

镜像本身不包含任何登录态或凭据，容器以 UID/GID 10001 运行，家目录为 `/home/looper`。默认的 `compose.yaml` **不会**持久化 `/home/looper`，因此默认写入 `/home/looper` 下的 CLI 登录态会在重建容器后丢失。要在重建容器后保留登录态，请将可写持久卷挂载到 `/home/looper`（赋予 UID/GID 10001 写权限），或将 `CODEX_HOME`、`GROK_HOME`、`CLAUDE_CONFIG_DIR` 指向持久卷上的路径。`agy` 将登录态保存在家目录下（Looper 通过 `HOME` 定位登录并清除 `GEMINI_CLI_HOME`），因此保留 `agy` 登录态需要为 `/home/looper` 挂载可写持久卷。请在运行中的容器内以 UID 10001 登录各 CLI；切勿挂载宿主机 `HOME`、宿主凭证目录或宿主钥匙串。

- **`codex`。** 执行 `docker compose exec looper codex login --device-auth`，按输出的一次性验证码和链接在浏览器完成登录（如账号或工作区未开启设备码登录，需先在 ChatGPT 安全或工作区设置中开启）。可用 `docker compose exec looper codex login status` 查看状态，用 `docker compose exec looper codex logout` 退出登录。登录态写入 `$CODEX_HOME/auth.json`（默认 `/home/looper/.codex/auth.json`；未挂载 `/home/looper` 且未将 `CODEX_HOME` 指向持久卷时，重建容器后会丢失）。也可以在**设置 → LLM Providers** 中配置 API key。
- **`dsh`。** Looper 运行 `dsh` 不需要交互式 CLI 登录。在**设置 → LLM Providers** 中配置 API key 即可；Looper 在 `/var/lib/looper`（`runtime` 卷）下维护 `dsh` 的私有状态，并在启动时传入已配置的密钥。在 Looper 之外单独运行 `dsh` 时，凭据读取自 `$DSH_HOME/.credentials.yaml`（默认 `/home/looper/.dsh/.credentials.yaml`）或环境变量 `DEEPSEEK_API_KEY`。
- **`grok`。** 在 Looper 中，`grok` 运行时仅支持其自身的 OAuth 登录（`grok-login`），不支持在**设置 → LLM Providers** 中配置 API key（启动时会清除 Grok 的 API key 环境变量）。执行 `docker compose exec looper grok login --device-auth`，按终端输出的链接和验证码在浏览器完成登录；用 `docker compose exec looper grok logout` 退出登录。登录态写入 `$GROK_HOME/auth.json`（默认 `/home/looper/.grok/auth.json`；未挂载 `/home/looper` 且未将 `GROK_HOME` 指向持久卷时，重建容器后会丢失）。
- **`claude`（Claude Code）。** 使用订阅 OAuth 时，执行 `docker compose exec looper claude auth login` 并按浏览器提示完成登录；用 `docker compose exec looper claude auth status` 查看状态，用 `docker compose exec looper claude auth logout` 退出登录。在 Linux 上，登录态写入 `CLAUDE_CONFIG_DIR`（`$CLAUDE_CONFIG_DIR/.credentials.json`，默认 `/home/looper/.claude/.credentials.json`，以及 `/home/looper/.claude/` 和 `/home/looper/.claude.json`；未挂载 `/home/looper` 且未将 `CLAUDE_CONFIG_DIR` 指向持久卷时，重建容器后会丢失）。也可以在**设置 → LLM Providers** 中配置 API key，或通过 `CLAUDE_CODE_OAUTH_TOKEN` 传入由 `claude setup-token` 生成的令牌。
- **`agy`（Antigravity CLI）。** `agy` 仅支持其自身的 Google OAuth 登录。执行 `docker compose exec looper agy`，在浏览器中打开终端输出的 Google 登录授权链接；在 `agy` 中运行 `/logout` 退出登录。在无系统钥匙串的容器中，`agy` 将登录态保存在 `/home/looper`（与 `~/.gemini/` 同级），且 Looper 通过 `HOME` 定位登录并清除 `GEMINI_CLI_HOME`；要使登录态在重建容器后保留，请将可写持久卷挂载到 `/home/looper`。

## 派生镜像：Claude Code

从仓库根目录先构建基础镜像，再构建示例。继续使用[安装](#安装)时的 Compose 项目和数据库密码文件。

```sh
LOOPER_IMAGE=looper:local docker compose -f compose.yaml build looper
docker build -t looper:claude-code - < docker/examples/claude-code/Dockerfile
export COMPOSE_FILE=compose.yaml:docker/examples/claude-code/compose.override.yaml
docker compose up -d --no-build --wait
```

如果希望在本地派生镜像中预先打入 Claude Code 而不是首次启动时下载，可使用此示例。示例使用 Linux 原生 CLI，以 UID/GID 10001 运行。第二条命令可以加 `--build-arg LOOPER_BASE=<镜像引用>`，选择本机 Docker 已有的其他 Looper 基础镜像。覆盖文件选择派生镜像，设置 `LOOPER_INSTALL_CLAUDE_CODE=0` 和 `LOOPER_INSTALL_AGY=0` 以关闭首次启动下载，并把 `claude_config` 卷挂到 `/var/lib/looper-cli/claude`（`CLAUDE_CONFIG_DIR`）。后续 Compose 命令请继续使用同一覆盖文件。

- **API key。** 在 **设置 → LLM Providers** 输入密钥并配置端点和模型，然后在该模型的 Agent Profile 中选择 **Claude Code**，并将 profile 分配给对应角色。
- **OAuth。** 选择使用 `claude-subscription` Provider 的 Claude Code profile。在同一 Compose 项目中执行一次 `docker compose exec looper claude auth login`，按浏览器指引登录。用 `docker compose exec looper claude auth status` 查询状态。Claude Code 将 Linux 登录保存在可写卷上的 `CLAUDE_CONFIG_DIR`，重建容器后仍可读取。CLI 提示登录即将过期时，重新执行登录命令。参见 [Claude Code 凭证管理](https://code.claude.com/docs/en/authentication#credential-management)。

禁止挂载宿主 HOME、宿主凭证目录或宿主钥匙串。构建参数、构建上下文和镜像层均不得包含凭证。

退出登录时执行 `docker compose exec looper claude auth logout`。如需清除卷上的登录和其他 Claude Code 配置，先退出登录，再执行 `docker compose rm -sf looper`。根据实际 Compose 项目名，用 `docker volume rm` 仅删除 `<项目名>_claude_config`。执行 `docker compose up -d --no-build --wait` 重新创建卷后再登录。

更新 CLI 时，参考新版本的 [Anthropic 发布清单](https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases/2.1.332/manifest.json)，修改示例 Dockerfile 中的 `CLAUDE_VERSION` 和两个 Linux SHA-256 值。重建镜像并用同一个命名卷重建 Looper 容器。GitHub Actions 在原生 amd64 和 arm64 上通过合成 Provider 验证示例。

## 备份与升级

下面的步骤需要调用操作者 API。先在终端定义此函数，再用 `looper_api system/drain '{"scope":"runs","timeout_seconds":1200}'` 开始排空，并用 `looper_api system/drain_status '{}'` 查询进度。

```sh
looper_api() {
  docker compose exec -T looper python - "$1" "$2" <<'PY'
import sys
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

token = Path("/var/lib/looper/operator-token").read_text().strip()
request = Request(
    "http://127.0.0.1:8767/api/v1/" + sys.argv[1],
    data=sys.argv[2].encode(),
    headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
)
with build_opener(ProxyHandler({})).open(request, timeout=10) as response:
    print(response.read().decode())
PY
}
```

1. 在维护窗口前备好新旧镜像，按固定摘要核验，并记下旧版本、Compose 项目、卷名及要跟踪的任务。暂停外部写入方和可能写入数据的命令型日程，等待已启动的命令退出。Agent 排空期间仍会放行命令型日程。
2. 旧容器运行时，带上操作者 Bearer token，向 `POST /api/v1/system/drain` 发送 `{"scope":"runs","timeout_seconds":1200}`。每 10 秒向 `POST /api/v1/system/drain_status` 发送 `{}` 查看阻塞项，直到 `phase=drained`。该范围会等待 Worker 和 Reviewer。轮询为 30 秒租约续期，保持轮询直到开始停机。
3. 20 分钟后仍有阻塞时，向 `POST /api/v1/system/drain_cancel` 发送 `{}` 并改期。如果必须继续，明确接受任务中断，记录运行 ID 和已经发生的外部写入。执行 `docker compose stop looper`，检查退出码和日志，确认是正常退出、应用达到 15 秒清理截止时间，还是 Docker 强杀。让 PostgreSQL 保持运行，在暂停所有写入的条件下做全量数据库备份，并同时归档运行卷。
4. 将 `LOOPER_IMAGE` 指向已核验的目标摘要，保持 `LOOPER_PULL_POLICY=never`，执行 `docker compose up -d --no-deps --wait looper`。确认就绪且迁移完成。用 `POST /api/v1/tasks/detail`、`POST /api/v1/runs/for_task` 和 `POST /api/v1/runs/get` 检查任务、重派步骤及旧运行记录。复查外部写入后，再恢复外部写入者和日程。新容器启动后会重新开放准入。

使用 PostgreSQL 容器里的 16 版工具做备份，另行记录数据库角色和授权。在同一个维护点归档运行卷及另外挂载的项目卷、配置卷。

```sh
umask 077
docker compose exec -T postgres pg_dump -U postgres -Fc looper > looper.dump
docker compose exec -T postgres pg_restore --list < looper.dump
docker compose run --rm --no-deps -T --entrypoint tar looper -C /var/lib/looper -cf - . > looper-runtime.tar
```

对归档限权和加密。升级前请在隔离的数据库和运行卷演练恢复，并关闭渠道外发。自动迁移备份会省略来源事件的数据行，因此还需保留上面的全量归档。

## 强制停机后恢复

保留 `database` 和 `runtime` 命名卷。先看迁移与备份日志，处理故障后用同一版本重试。如果要回退，先保全新版本的数据库和运行状态，将升级前成对的备份恢复到独立卷，再让旧镜像使用恢复后的数据库。重新接入前，应核对备份点以来的写入。

服务会将未结算的运行标为中断，也可能用新的运行 ID 和原有工作区重派步骤。手动重试前，先核对发件箱回执、远端 Git 引用和提交、以及已有的 PR 评论。同一渠道、同一业务键可以复用已发送的回执。Telegram 未确认的发送在重启后会标为不确定。Lark 可以在平台支持的去重窗口内重试。换键、直接发送或通过发件箱之外的路径写入，都可能造成重复。

## 暂未支持

- 公开发布的 Looper 镜像。
- 任务容器。若导入的数据库启用了任务容器守卫，请在切换前关闭，并检查此前被暂停的容器。
- Bubblewrap 进程约束。
