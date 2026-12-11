# RFC：dashboard 的 HTTP API 认调用者（v0）

- **状态：** 提案。第 7 节的 D4 已由维护者确认，其余决定按建议写下。
- **开发计划：** [长程 Agent 上下文体系开发计划](../../plans/2026-10-13-long-horizon-agent-context.zh-CN.md) 第 5.2 节「dashboard 的 API 不验证调用者」（looper #181 评审发现）。
- **最近更新：** 2026-12-01（本机登录改为一次性链接，见 4.3；第 3 节是当时的方案比较，保留原文）

## 1. 背景与目标

`looper serve` 的 HTTP API 不认身份。`request_guard.py` 只挡浏览器里别的网站的页面（按 `Origin`）和 DNS 重绑定（按
`Host`），不带 `Origin` 的客户端照样能调。本机上任何进程都能调用：有 shell 的规划者或 Worker 可以
`PUT /api/tasks/:id/roles/:key`，记成用户写的版本；同样也能改用户给任务选的 Agent Profile、在关卡里替用户发言、启动或
停止任务。所有「用户的选择优先」的规则都依赖「写接口的调用者就是用户」这一点。

**目标：**

- 用户自己的接口（`/api/` 下除 agent 工具以外的全部路由）只认用户的凭据：没有或不对就 401，并说明原因；
- 浏览器里的 dashboard 在本机用一条命令登录（4.3），书签和聊天消息里的链接在会话有效期内照旧能打开；
- `looper` CLI、评测 runner、测试夹具都换成带凭据的调用；
- agent 进程拿不到用户的凭据：它们的 MCP 工具照旧只用各自的令牌，只管自己的任务和席位；
- 已有安装升级后照旧能用：第一次启动时生成凭据，`looper service restart` 自己读到它。

**不做：** 不把同一个系统用户下的进程彼此隔开（见第 5 节）；不加多用户或权限分级；不改 agent 工具
（`/api/agent/v1/`）的令牌。

## 2. 调用方清单（读代码得出）

| 调用方 | 怎么调 | 现在带什么 | 之后带什么 |
|---|---|---|---|
| 浏览器里的 dashboard（`web/src/lib/api.ts`） | 同源 `fetch` 和 `EventSource`（任务活动、聊天的 SSE） | 什么都不带 | 一次性链接（4.3）或账号密码登录后拿到会话 cookie，HttpOnly，由浏览器自动带上，前端代码不改 |
| Vite 开发服务器（`web/vite.config.ts`） | 把 `/api` 代理到 `localhost:8767`，保留 `Host` 和 `Origin` | 什么都不带 | 浏览器发给同一主机的 cookie 不分端口：先在同一浏览器里登录一次服务端口（`looper dashboard` 打开的是 `127.0.0.1` 时，开发服务器也用 `127.0.0.1`），代理就把 cookie 转过去 |
| `looper service install/start/restart/status`（`service.py` 的 `_get_status`） | `GET /api/status` 等服务起来、显示任务数和自检结果 | 什么都不带 | 从服务单元的 `--runtime-root` 读令牌文件，带 `Authorization: Bearer` |
| `looper doctor`、`looper config export/import`、`install.sh` | 不调本机 API（读服务管理器、直连数据库、访问 GitHub） | — | 不变 |
| `looper mcp-server`（Manager、规划者、步骤运行的 MCP 工具） | `/api/agent/v1/tools` 和 `/api/agent/v1/ops/<tool>`，`Authorization: Bearer <各自的令牌>` | 各自的令牌（`ops.service`、`ops.planner`、`ops.room`） | 不变；这些令牌开不了用户的接口 |
| Telegram、Lark、网页聊天渠道 | 在 `looper serve` 进程里直接调函数 | — | 不变；它们发出的 dashboard 链接在已登录的浏览器里直接打开，否则先显示登录页 |
| 评测 runner（`evals/prompt_regression/runner.py` 的 `Api`，`dialogs.py` 也用它） | 启动 `looper serve`，轮询 `/api/status`，再建任务、读活动 | 什么都不带 | 从它给服务的 runtime root 读令牌文件 |
| 测试 | 大多直接调 `_route_api`，不经过连接；`test_request_guard`、`test_config_imports`、`test_db_backup` 走真实连接 | 什么都不带 | 走连接的带上令牌 |

## 3. 方案对比

| 方案 | 做法 | 浏览器免登录 | 挡住「照文档 curl 一下」的 agent | 代价 |
|---|---|---|---|---|
| **A. 用户令牌 + 本机浏览器自动登录（推荐）** | 服务第一次启动时在 runtime root 生成令牌文件（0600）；本机浏览器加载 dashboard 页面时，服务在响应里设 HttpOnly、SameSite=Strict 的 cookie；CLI 读文件；其他浏览器用 `looper auth set-password` 设置的账号和密码登录 | 本机是 | 是：要么读用户的令牌文件，要么伪造浏览器的请求头，都是有意为之 | 服务端管理密码和会话；前端不改 |
| B. 只用带令牌的登录链接（Jupyter 式，未采用） | 每个新的浏览器会话先打开含令牌的 URL | 否：书签和聊天里的链接打开就是 401，升级后已打开的页面也失效 | 是，且不能靠伪造请求头绕过 | 每次都要先拿到链接；聊天消息里不能放令牌 |
| C. 写接口只认浏览器的同源请求 | 写请求必须带等于 `Host` 的 `Origin`（或 `Sec-Fetch-Site: same-origin`） | 是 | 否：curl 加一个请求头就过；读接口照旧敞开 | 最小，但几乎不设防 |
| D. 按连接查发起进程 | 用 `lsof` 等查出本机连接的 PID，是 agent 进程树里的就拒绝 | 是 | 部分：`setsid`、两次 fork 就脱离进程树 | 依赖平台、每个请求多一次进程查询 |
| E. 系统层面隔开 agent | agent 用另一个系统用户或沙箱跑，读不到用户的文件 | 是 | 是，真正的边界 | 改动运行时的启动方式和文件权限，超出本 PR |

选 A：它是唯一既不改用户的使用方式（书签、聊天链接、升级后不用重新登录）、又让 agent 不能「顺手」以用户身份调用的
做法。连不上自动登录的浏览器改用账号和密码（第 4.4 节），用户凭据不进 URL。E 记为待办（第 8 节）。

## 4. 设计

### 4.1 令牌文件

- 位置：`<runtime root>/operator-token`（默认 `~/.looper/operator-token`），一行，`secrets.token_urlsafe(32)` 生成。
- runtime root 不存在就以 0700 创建；打开目录后用 `fstat` 检查，必须属于当前用户且组和其他用户都不能写，已有的
  0755 目录可以沿用；组可写的（umask 为 002 的系统上自己建的目录）拒绝启动并提示 `chmod go-w`，因为同组的人能把
  令牌文件换成别的东西。`looper service install` 和评测 runner 自己建的 runtime root 一开始就是 0700。runtime root 可以是符号链接，检查的是它指向的目录；属主或权限不安全就拒绝启动，提示修复。
- `looper serve` 启动时、连数据库和监听端口之前读它；文件不存在就生成：先写同目录的临时文件（0600），再用
  `os.link` 原子地放到位，两个同时启动的服务不会各写一个；已经存在就用已有的，所以重启不换令牌，已登录的页面和
  CLI 不受影响。
- 文件相对已打开的目录以 `O_NOFOLLOW | O_NONBLOCK` 打开（换成 FIFO 也不会卡住启动），只用同一个描述符 `fstat`
  检查和读取，最多读 4096 字节；必须是当前用户的普通文件，权限正好 0600。符号链接、FIFO、目录、属主不符或内容不是
  令牌就拒绝启动，提示删掉再启动；
  文件权限过宽也拒绝启动，提示 `chmod 600`，不自动改权限。
- 换令牌：停服务，删文件，再启动。已登录的页面重新加载一次即可。

### 4.2 路由分类（类型化，不按子串）

`operator_auth.Access` 四类，先匹配登录路径，再按路径前缀（API 的命名空间）分，分发也按同一个分类走：

| 类别 | 路径 | 认什么 |
|---|---|---|
| `SIGN_IN` | 精确匹配 `/login`、`/logout` | 登录和退出（4.4）；不先要求用户凭据 |
| `DASHBOARD` | 其余 `/api/` 以外的路径：构建好的 dashboard 文件 | 静态资源公开；页面需要会话（4.3、4.4），否则显示登录页 |
| `AGENT` | `/api/agent/v1/`，包括 `OPTIONS` | 各 agent 自己的令牌，由 `ops.service`、`ops.planner`、`ops.room` 检查；用户令牌开不了 |
| `OPERATOR` | `/api/` 下其余全部，包括未知路径和 `OPTIONS` | 用户令牌（只认 `Authorization: Bearer <token>`）或有效会话 cookie |

`/api/` 下没有不认凭据的路由：`/api/status` 也要凭据（它的唯一非浏览器调用方
`looper service` 读得到令牌文件）。未知的 `/api/` 路径没有凭据时也是 401 而不是 404，不暴露哪些路由存在。
只有 `DASHBOARD` 的 `OPTIONS` 直接回答 204；agent 和用户接口都先认各自的凭据，`OPTIONS` 没有凭据时 401，
凭据对但没有对应方法时 404。

检查在读请求体之前做（和 `request_guard` 一样），没有凭据的请求连配置导入的上传都开始不了。比较用
`hmac.compare_digest`。401 的正文说明怎么登录，但**不写令牌文件的路径**：agent 撞到 401 时不该从回答里学到去哪读。
每次拒绝记一条警告日志（方法、路径、对端地址），agent 试探用户接口会留下记录。

### 4.3 本机浏览器用一次性链接登录

页面加载本身不给任何凭据：没有会话的 dashboard 页面请求，不论来自哪里，都回答登录页。服务所在机器上：

1. 运行 `looper dashboard`（`--print` 只打印链接）。它读正在监听的服务发布的地址和私有的令牌文件；服务没在运行就不发请求。
2. 它用 `Authorization: Bearer <令牌>` 调 `POST /api/sign_in_link`。这个接口只认操作者令牌的 Bearer（会话和 cookie
   不行），只接受直连请求：TCP 对端和 `Host` 都是 loopback，且没有 `Forwarded`、`X-Forwarded-For`。
3. 服务返回 `/login?code=<随机码>`。码在内存里只存摘要，用一次即废，60 秒过期，最多同时 20 个。
4. 命令把链接写进 runtime root 下 0600 的 `dashboard-sign-in.html`，让浏览器打开这个文件，码不出现在命令行参数里。
5. `GET /login?code=`（同样只接受直连请求）换出一个会话：`looper_session_<端口>`，随机 ID，`HttpOnly`、
   `SameSite=Strict`、`Max-Age=604800`，不设 `Secure`（本机地址是 http）。响应是一个跳到 `/` 的页面而不是 303：
   链接从文件或别的程序打开时，下一个请求由本服务的页面发起，才会带上 Strict cookie。

链接会话和密码登录共用一套（4.4）：7 天、可退出，服务重启后仍然有效。agent 运行内这条命令被拒绝。

**令牌 cookie：** `looper_operator_<端口>` 不再被任何接口或页面接受；登录页和登录成功的响应见到它就让它过期。

### 4.4 账号和密码

用不了一次性链接的浏览器（另一台机器、经反向代理）用服务所在机器上
`looper auth set-password [--user NAME] [--runtime-root DIR]` 设置的账号和密码登录。账号默认 `admin`，
只接受 `[A-Za-z0-9._-]{1,64}`；密码至少 8 个字符，只用两次无回显提示读取，不接受命令行参数，两次不同就不改文件。
runtime root 默认与 `looper serve` 相同。`looper auth clear-password [--runtime-root DIR]` 删除密码文件。

密码保存在 `<runtime root>/operator-password`，与令牌共用安全目录和文件检查：目录属于当前用户且组和其他用户不可写；
文件是当前用户的普通文件，权限正好 0600，最多 4096 字节，用 `O_NOFOLLOW | O_NONBLOCK` 打开后在同一描述符上检查和读取。
设置密码先写同目录的 0600 临时文件，`fsync` 后用 `os.replace` 原子替换；不安全或损坏的已有文件不会用于验证。
文件为一行 JSON，字段为 `user`、`scheme: "scrypt"`、`n: 32768`、`r: 8`、`p: 1`、`salt` 和 `hash`；
后两项是 URL-safe base64，每次设置生成 16 字节新盐，以 `hashlib.scrypt` 计算 32 字节摘要，`maxmem` 为 64 MiB。
读取时验证 scheme、字段和 base64，`n` 必须是 `[2**14, 2**20]` 内的二次幂，`r`、`p` 在 `[1, 32]` 内。
验证时即使账号不符也计算 scrypt，账号和摘要都用 `hmac.compare_digest` 比较。

- **页面：** 没有有效会话（或操作者 Bearer 令牌）的 dashboard 页面请求回答 200 登录页；静态资源仍公开。
  `GET /login` 也显示登录页，已登录时 303 到 `/`。登录页是无脚本、自带明暗配色 CSS 的 HTML，
  表单向 `/login` 提交 `username` 和 `password`，账号预填 `admin`，密码使用 `type=password`、`autocomplete=current-password`。
  没有密码文件时不显示表单，提示在服务所在机器运行 `looper auth set-password` 或在那台机器打开 dashboard。
- **登录：** `POST /login` 只接受最多 4096 字节的 `application/x-www-form-urlencoded` 正文；过大回答 413。
  必须带 netloc 等于 `Host` 的 `Origin`，缺少或不符回答 403。没有密码回答 401；文件不安全或损坏时记服务端错误，
  回答 503 并提示查看服务日志。账号或密码错误都回答 401 和相同的错误文本；成功创建会话，303 到 `/`。
- **会话：** `secrets.token_urlsafe(32)` 生成会话 ID，cookie 为
  `looper_session_<端口>=<id>; Path=/; HttpOnly; SameSite=Strict; Max-Age=604800`；仅 `dashboard_url`
  以 `https://` 开头时加 `Secure`。值不是用户令牌。有效期 7 天，最多 100 个；先清过期项，再淘汰最早的。
  密码会话每次验证还要求密码记录可用且与登录时一致。密码文件按 `stat` 的 inode、大小、
  `mtime_ns`、mode、uid 缓存，只有这些值改变才重新安全读取。
- **会话保存（链接会话和密码会话一样）：** `<runtime root>/operator-sessions`，与令牌、密码记录同样的目录和文件检查
  （上限 64 KiB），原子替换写入；不需要数据库迁移。内容为 `{"version": 1, "sessions": [...]}`，每项只有
  `digest`、`source`（`link` 或 `password`）、`created`、`expires`（整数秒）。`digest` 是以操作者令牌为密钥的
  HMAC-SHA256，输入是会话 ID 和登录依据（链接，或当时的密码摘要），所以文件里没有会话 ID 和令牌，换令牌或换密码后
  旧项对不上。每次验证都读文件，命令行的改动对运行中的服务立即生效；写入时对 runtime root 目录加 `flock`，服务和
  命令行不会互相覆盖。
- **会话结束：** 到期、退出、经 API 或命令行设置或清除密码（即使本来没有密码）、全部登出（4.7）、更换操作者令牌
  （服务重启读到新令牌时）。过期项在服务启动和写入时清掉。
- **失败时关闭：** 文件损坏、超限、权限或属主不对、是符号链接时，任何会话都无效，服务照常启动并记一条错误日志
  （同一原因只记一次）；Bearer 不受影响。之后一次新的登录会用只含它自己的新文件替换它。写不进会话时登录回答 503；
  退出时改写失败就删除整个文件。
- **限速：** 在计算 scrypt 前按 TCP 对端检查；同一对端连续失败 5 次后锁 60 秒，再失败锁定时间翻倍，最多 900 秒；
  成功清掉该对端的失败记录。全局滑动 600 秒内超过 30 次失败时，所有对端都锁定，直到窗口内失败数减少到不超过 30。
  被锁的尝试回答 429、`Retry-After` 秒数和等待提示，不再次计数；代理后的浏览器共用代理地址的额度，
  `X-Forwarded-For` 和 `Forwarded` 不参与计数。登录尝试逐个处理（检查、scrypt、记录），并发请求不能在第一次失败
  记下前一起通过检查，同一时刻也只有一个 scrypt 占用内存。
- **退出：** `POST /logout` 同样必须带同源 `Origin`，结束 cookie 中的会话，303 到 `/login`，同时清除会话和令牌
  cookie（`Path=/; Max-Age=0; HttpOnly; SameSite=Strict`）。`/login` 只接受 GET、POST，`/logout` 只接受 POST；
  其余方法回答 405。
- **响应和日志：** 每个登录页及 `/login`、`/logout` 的所有响应均带 `Cache-Control: no-store`、
  `Referrer-Policy: same-origin`（不用 `no-referrer`：那样浏览器提交表单时 `Origin` 为 `null`，同源检查会拒绝登录；
  `same-origin` 同样不向其他站点发送来源）和
  `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'`。
  错误文本 HTML 转义。登录日志只写对端和 `failed`、`succeeded`、`locked`，绝不记录正文、账号或密码。

除 `GET /login` 的 `code`（4.3）外，`code`、`token` 查询参数均忽略；未设置密码时只能用一次性链接。

### 4.5 调用方的改动

- `looper service`：`unit_settings` 多读出单元的 `--runtime-root`；`_get_status(port, token)` 带上令牌。等服务起来时
  每次轮询都重新读文件（升级后第一次启动才生成）。401 也算服务在回答：状态行显示 `unauthorized`，说明令牌文件里的
  令牌被拒。
- 评测 runner：`Api` 带一个令牌；`running_server` 轮询时读 runtime root 下的令牌文件，读到并且服务回答才算起来。
- 测试：走真实连接的夹具给服务一个令牌并带上它。`AgentHTTPServer(operator_token=None)` 且没有有效会话时用户接口全部 401，
  漏传凭据的调用方会马上失败，而不是悄悄敞开。
- CLI：新增 `looper auth set-password`、`looper auth clear-password`；其他浏览器通过 `/login` 登录，前端 API 调用仍由浏览器自动带 cookie。

### 4.6 迁移

新版本第一次启动生成令牌文件；`looper service restart` 从单元的 runtime root 读到它；目录或已有文件的属主、权限不安全时，
先按启动提示修复。改为一次性链接的版本升级后，浏览器里原有的令牌 cookie 不再被接受：打开着的页面下一次请求得到 401，
重新加载看到登录页；在服务所在机器上运行 `looper dashboard`，或用账号密码登录。旧版本的 CLI 对新服务调用
`service status` 会显示没有回答，升级 CLI 即可（`install.sh` 本来就一起升级）。

### 4.7 全部登出

`looper auth sign-out-everywhere [--runtime-root DIR]`（本机离线命令），或只认操作者身份的
`POST /api/v1/auth/sign_out_everywhere`（`loopercli auth sign-out-everywhere`）。两者都删除会话文件；API 和经 API 的
改密码同时作废还没用过的登录链接，离线命令碰不到运行中服务内存里的链接码，它们最多 60 秒后过期。

## 5. agent 还能做到什么

agent 和服务以同一个系统用户运行，本 PR 不改这一点。这里写清边界：

- **拿不到的：** 令牌不在任何 agent 的环境变量、命令行、prompt、MCP 配置里；401 的回答不提令牌文件在哪。agent 照
  文档 `curl` 用户接口得到 401。agent 的 MCP 令牌只开它自己的工具，开不了用户接口。
- **有意为之仍能做到的：** 有 shell 的 agent 能读 `<runtime root>/operator-token`（0600 只挡别的系统用户；Codex 的
  `workspace-write` 沙箱、Claude Code 的 Bash、Grok、OMP 都不限制读）；也能伪造浏览器的请求头（`Sec-Fetch-*`、`Host`）
  拿到 cookie。这两件都不是完成任务时会顺手做的事，而且会出现在运行记录的工具调用里。
- **数据库：** agent 继承服务的环境变量，其中有 `LOOPER_DATABASE_URL`；没设时默认的本机 DSN 不带密码。有 shell 的 agent
  能直接连数据库写任何东西，绕过 API。这是比 API 更大的一扇门，本 PR 不处理，记为待办（第 8 节）。
- **cookie 跨端口：** 浏览器把 `127.0.0.1` 的 cookie 发给这台机器上任何端口。用户在同一个浏览器里打开某个 agent 起的
  本机服务（比如 Worker 的前端开发服务器）时，那个服务收得到这个 cookie。只有 https 才能用 `__Host-` 前缀避免。

真正把 agent 和用户分开需要系统层面的隔离（第 3 节方案 E）。

## 6. 测试与验证

- 每类路由（`DASHBOARD`、`SIGN_IN`、`AGENT`、`OPERATOR`）各在真实连接上测：不带凭据、错的令牌、对的令牌（Bearer 和 cookie）、
  agent 的 MCP 令牌；另一个端口名字的 cookie 不算数；未知的用户 API 路径没有凭据时 401；agent 和用户 API 的
  `OPTIONS` 没有凭据时 401，带正确凭据时 404；配置导入的上传在读请求体之前就被拒。
- `tests/test_operator_token_launch_db.py` 在设置 `LOOPER_TEST_DATABASE_URL` 时，用新数据库、临时 runtime root 和
  一次性端口运行真实 eval runner 的 fake 模式，捕获 Manager、Planner、Worker 和 Reviewer 的启动：完整环境、argv、
  cwd、转发的 stdin，以及 prompt、MCP、settings 文件和插件目录里的文本。断言这些输入都没有用户令牌，环境变量名也
  没有 `OPERATOR_TOKEN`；临时让 `serve` 导出令牌时应失败。没有测试数据库时跳过，不算验证通过。
- 本机登录：没有会话的页面加载只得到登录页；链接只能用一次、过期作废，只认直连请求；签发接口只认操作者令牌的
  Bearer；会话 cookie 的值不是令牌；令牌 cookie 不被接受并被清除。
- 登录页：返回表单或未设密码提示；资源公开；登录和退出所有响应具备 4.4 的三个安全响应头。
  登录成功 303，cookie 属性齐全且值不是令牌；HTTP 不带 `Secure`，HTTPS 带；错账号和错密码的 401 文本相同。
  缺失或外来 `Origin` 的登录、退出拒绝，超过 4096 字节的正文 413；日志不含账号、密码或正文；不支持的方法 405。
- 密码文件：0600、摘要不含明文、验证账号和密码、新盐、清除，以及 0644、符号链接、FIFO、损坏记录的拒绝；CLI 的匹配、
  不匹配、过短、非法账号、默认和自选账号、清除及无密码参数。会话过期、设置及清除密码后均失效，最多保留 100 个。
- 会话保存：重启后仍有效；到期、退出、API 与命令行的改密码和全部登出、换令牌之后重启仍无效；文件里没有会话 ID 和令牌；
  损坏或不安全的文件不接受任何会话且服务照常启动；过期项会清掉。
- 限速：5 次失败锁 60 秒，锁定时不调用 scrypt；超时后成功重置，后续失败翻倍至 900 秒；31 个不同对端失败后锁住新对端。
  退出结束会话并清两个 cookie。
- 令牌文件：缺少的 runtime root 创建为 0700，组或其他用户可写、属主不符的目录拒绝启动；文件首次生成且为 0600，
  重启读到同一个。0644 文件拒绝启动且权限不变，符号链接和目录拒绝；检查后路径被换成符号链接，不能读到替换后的令牌。
- `looper service`：状态查询带上单元 runtime root 里的令牌，401 显示 `unauthorized`。
- 变异验证：故意改坏检查（分类把 `/api/` 当成 `DASHBOARD`、跳过凭据比较、cookie 不带 `HttpOnly`），对应测试应失败。
- 真实路径的验证目标：一次性端口上的 `looper serve`（新数据库、临时 runtime root、替身 Claude），无头 Chrome 打开
  dashboard 用一次性链接登录后能看到数据；`looper service` 的状态查询带令牌能读到；用一次替身模式的评测（`run --mode fake`）
  检查 runner 的调用。不改模型可见的内容，不跑真实评测；环境不可用的项目单独报告，跳过不算通过。

## 7. 决定

- **D1 方案 A**，理由见第 3 节。
- **D2 `/api/` 下没有不认凭据的路由**，连 `/api/status` 也要令牌：它的唯一非浏览器调用方读得到令牌；不为不存在的
  监控方另开健康检查路由。
- **D3（2026-12-01 起作废）** 原决定是本机自动登录的 cookie 值就是令牌本身。现在浏览器只拿会话 ID，不拿令牌；会话跨服务重启保留（4.4）。
- **D4（待维护者确认取代）** 2026-10-18 维护者决定不提供登录链接或单次登录码，前提是本机浏览器能自动登录。本机登录的签发条件收紧后（4.3），改为本机用 60 秒一次性链接登录；URL 里只有这个短期码，没有长期令牌。其他浏览器仍用账号和密码（4.4）。
- **D5 不给 Claude Code 加读令牌文件的拒绝规则**：Bash 的 `cat` 照样读得到，规则还会把路径写进每个 agent 的命令行
  （运行记录和 `ps` 都看得到）。

### 7.1 默认安全：首装凭证与启动判定（D6）

- 绑定地址分两类：只有 127/8、`::1`、`localhost` 算回环，其余（`0.0.0.0`、`::`、空串、局域网或公网地址、任何主机名）一律按暴露处理。`looper/agents/exposure.py::decide` 是纯函数：
  - 回环且没有可用密码：启动，同一个 runtime root 只提示一次（标记文件 `auth-notice-v1`，只写服务日志，不进自检、`service status` 和 dashboard）；
  - 暴露且没有可用密码：拒绝启动，在监听、连数据库之前退出；
  - 暴露、有密码、`public_url` 不是 https：启动，每次启动都告警；其余：正常启动。
- 全新 runtime root（没有 `operator-token`）第一次启动，在同一把 root 锁里生成随机用户名（`looper-` 加 8 位十六进制）和 24 个字符的随机密码；token 已存在就永不生成，已有安装不被强制，并发启动只生成一次。哈希写入 `operator-password`，明文写入 0600 的 `sign-in-credentials`，改密码（CLI 或 API 的 set/clear）时删除它。`looper auth show-password` 读它，`looper auth set-password --generate` 给已有安装补一对。日志和 `looper serve` 的输出里没有用户名、密码，只有一句指向这个文件的话。
- `looper service install` 在 TTY 上显示一次凭证，并在没有 client 文件时调用 `loopercli login --local`：它用 operator token 走回环向本机服务申请一个 `lpc_` 客户端 token，验证后以 0600 写入 client 文件，operator token 不写进去。
- `looper service install/restart/upgrade` 在停服务之前做同一个判定；upgrade 还让目标版本自带的 `exposure` 先判一遍（目标版本带这个模块时）。
- 登录页不再预填用户名。
- **v2.15.56/57 兼容钩子（不要当死代码删）**：这两个版本的 `looper service upgrade` 在停服务之前，用目标版本的 `ops_config.read_file` 检查 ops 文件，遇到 `OpsConfigError` 就中止。`read_file` 通过调用方栈帧识别这段旧脚本（顶层是 `__main__`，有 `done`、`sources`，`ops_file` 等于被读的路径，且没有 `runtime_root`），只对“暴露绑定、有 token、没有密码”拒绝，提示用旧版有的 `looper auth set-password`。其他调用方（serve、auth、service status/stop）不受影响，所以拒绝不会挡住修复。ops 文件不在 `<root>/ops/server.toml` 时 runtime root 未知，不检查（靠发布说明）；`--skip-ops-check` 可绕过。升级来源不再有 v2.15.56/57 时可以删除。

### 7.2 凭证作用域与暴露面（D7）

- **会话密钥**：浏览器 session 的摘要用 runtime root 里单独的 `session-key`（32 字节随机，0600，生成方式同 token）做 HMAC 密钥，不再用 operator token。换 token 不登出浏览器，Bearer 泄露也伪造不出 session 摘要；删掉 `session-key` 重启，所有浏览器重新登录一次。
- **`direct_local`**：operator Bearer、agent token（`/api/agent/v1`）、`lmr_` 和 `lpc_` 只在“来自本机自己的直连请求”时被接受：对端是回环，或等于它连上的监听地址（绑定到具体 IP 时 `_local_url` 就是这个地址）；Host 是回环名、该地址或绑定的主机名；没有 `Forwarded`、`X-Forwarded-For`、`X-Forwarded-Host`、`X-Forwarded-Proto`、`X-Real-IP`、`Via` 中的任何一个。经同机反向代理的请求带转发头，算远程。浏览器 session 不受此限。没有“允许远程 operator Bearer”的开关。
- **`lpc_` 收窄**：`config.export`、`config.import_preview`、`config.import_upload`、`config.import_apply`、`config.import_cancel`、`system.check`，以及 Manager 工具生成的 `config_export`（让服务器写一份不含秘密的导出文件）按类型设为 `operator_only`（流式上传在读第一个字节之前就拒绝）；`tests/test_client_secret_scope.py` 另有目录守卫：client 能调的操作，结果 schema 里不能出现 `api_key`、`secret`、`token`、`password` 等字段名，已知的脱敏例外写在测试里。`loopercli config ...`、`loopercli doctor` 改为需要 `--operator-token-file`。
- **Host 白名单**（`request_guard.refusal`）：绑定到非回环地址时，接受任何 IP 字面量、`localhost`、`public_url` 的主机、绑定的主机名，以及只能写在 ops 文件里的 `[server] allowed_hosts`；其余 403，提示加入 `allowed_hosts`。回环绑定额外接受 `public_url` 主机和 `allowed_hosts`。
- **持久化的分来源登录限速**：`<root>/login-limits`（0600，同一把 root 锁，最多 1024 个来源，闲置 24 小时丢弃）。来源键不由客户端选择：直连对端 IP（IPv6 按 /64 合并）；转发头只对回环对端有意义，其他对端带的转发头不信。回环对端带转发头（同机反代）时，默认所有这类请求共用 `fwd:unknown` 一个计数；只有 ops 文件里 `[server] trusted_proxy = true`（反代自己追加 `X-Forwarded-For`）时，才按最右一项分别计数，键带 `fwd:` 前缀。转发得到的来源永远不落进直连回环的计数，所以远程客户端写 `X-Forwarded-For: 127.0.0.1` 也锁不住本机 owner 的直连登录。单个来源：失败 5 次锁 60 秒，之后翻倍，最多 900 秒。超过 1024 个来源时先丢未锁定、失败次数少、更久没动的，被锁的来源不会因别的来源轮换而被清零。没有全局锁：10 分钟内总失败超过 30 次只记一条 WARNING，并在自检里出现 `sign-in attempts`。重启不清零。owner 被锁住时：在本机用 `looper dashboard` 的链接登录（不受限速），或删除 `login-limits` 文件后重启。

## 8. 待办

- agent 的环境里去掉 `LOOPER_DATABASE_URL`，或给 agent 一个不能写数据库的环境（第 5 节）。
- 系统层面隔开 agent 和用户（第 3 节方案 E）。
- 非核心：dashboard 收到 401 时显示一页说明（重新加载并按需登录），而不是各处的「status 401」。
