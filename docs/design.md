# Looper Agent System — 产品设计

本文是 agent 系统的产品设计，也是 `web/` dashboard 的界面设计参考（见文末「界面设计」）。

## 概述

Looper Agent System 是一个三层多 Agent 协作架构，通过统一消息总线将 **Manager（管家）**、**TaskRouter + Planner（编排器）**、**Worker（执行者）** 组织为一个可扩展的自主编程系统。

用户通过任意接入渠道（Web、Telegram、Lark）提出需求，系统自动完成任务分解、并发执行、质量验证和结果汇报。

---

## 架构

```
用户
 │
 ▼
Channel Adapter (Web / Telegram / Lark)
 │  ← 统一 MessageEnvelope 协议
 ▼
Manager（管家）
 │  ← 意图识别 + 任务下发
 ▼
TaskRouter（任务路由器）
 │  ← 每个 Task 分配独立 Planner
 ├─ Task A → Planner A → Worker(s)
 ├─ Task B → Planner B → Worker(s)
 └─ Task C → Planner C → Worker(s)
                            ↑
                      共享 WorkerPool
```

### 三层职责

| 层级 | 组件 | 职责 | 隔离方式 |
|------|------|------|----------|
| 接入层 | Channel Adapter | 协议转换，用户消息 → MessageEnvelope | 每个机器人一个 Adapter |
| 决策层 | Manager | 意图理解、任务创建、状态汇报 | 默认管家 + 操作者定义的场景管家，各自一个常驻 Claude Code 进程（stream-json 输入，每条消息一个 user turn；进程重启后用 `--resume` 续接会话） |
| 编排层 | TaskRouter + Planner | 任务路由；Planner 拆分步骤、按每个结果做决定、调度 Worker 和 Reviewer | 每个 Task 独立 Planner 实例，各自一个常驻 Claude Code 进程（和所有 agent 一样开放全部工具、跳过权限确认，由 role prompt 约束只做规划和决策；进程重启后用 `--resume` 续接会话） |
| 执行层 | WorkerPool | 子进程执行具体开发/验证任务 | 每个 Worker 独立子进程 |

---

## 核心概念

### Task（任务）

Task 是系统的一等实体，代表一个完整的用户需求。

```
状态流转: init（ready）→ pending → assigned → running → completed / failed / cancelled
```

- 新建的 Task 处于 ready（`init`，界面显示「Ready — not started」），不自动开始：用户在聊天里让 Manager 开始，或在 Tasks 页面点 Start 之后才进入 `pending`
- 每个开始了的 Task 分配独立的 Planner 实例
- Task 有一个工作区：建任务时点名的目录（不点名就是项目的默认目录）。按运行方式，任务直接在工作区里跑（原地），或在工作区所在仓库的一个 git worktree 里、自己的分支 `looper/<task_id>/task` 上跑：默认是新项目和点名了别的目录的任务用 worktree，已有项目原地；任务完成后 worktree 删掉、分支留给用户自己合并，Looper 不合并。同一个仓库上同时有几个任务、工作区里有没提交的改动、目录不在 git 里，建任务时都只提醒、不阻止。项目打开「操作者的笔记」时，规划者、执行者、评审者在提示词里拿到操作者的 Claude Code 为这个目录记下的自动记忆的只读副本，Looper 从不改它。设计见[任务的工作区 RFC](architecture/rfcs/task-workspaces-v0.zh-CN.md)，实现见 [Agent 系统架构](architecture/agent-system.md#task-workspaces)
- Task 结束（完成、失败、停止、取消）时 TaskRouter 停掉 Planner，连同它的 Claude 进程
- 最多 3 个 Task 并发执行，超出排队
- Task 的花费是它的 Planner、Worker、Reviewer 各次运行自身花费之和，按角色分开计，并附运行次数（见下文「花费与上下文」）；Manager 不计入。默认不设花费上限（RFC 决策 2），上限留给 M5 的项目执行配置

### Project（项目）

每个 Task 属于且只属于一个 Project。项目是任务的一个属性，任务在任何状态下都可以移到另一个项目。

- 项目有名称、描述、可选的默认目录、可选的背景（`background`）和可选的 harness 覆盖（`planner_harness_prompt`、`worker_harness_prompt`）。名称去掉首尾空白后是 1–80 个字符，忽略大小写不能重名
- 项目背景是这个项目的所有任务 agent 都该知道的内容，最多 10000 个字符，保存时去掉前后空行，`""` 表示清空。它加进这个项目的 Planner、Worker 和 Reviewer 的系统提示，不加给 Manager（Manager 面向所有项目）。三者的系统提示由 `looper/agents/system_prompt.py` 统一拼装，共五层：先是 harness（见下一条）；再是 `role_configs` 里可编辑的角色提示；背景不为空时接一段 `## Project: <名称>` 加背景；然后是任务段；最后是代码维护的契约（Planner 是 `REPLY_CONTRACT`，Worker 是 `WORK_CONTRACT`，Reviewer 是 `REVIEW_CONTRACT`），契约总在最后
- **harness 与 role**：harness 是 agent 的性格与稳定性（工作原则、边界、沟通方式），role 是这类 agent 的职责，两者分开存，怎么改 harness 都不会让 agent 丢掉职责。harness 由 `looper/agents/agent_settings.py` 统一解析，存在设置层（`agent_setting_layers`）：系统层没有设置时用仓库内置的公开通用版 `DEFAULT_HARNESS_PROMPT`（可一键恢复）；角色层（Settings → Roles）、项目层和项目里的角色层可以覆盖；Reviewer 在角色层和项目里的角色层没有自己的 harness 时跟随同一层的 Worker；为空都表示继承。每段最多 20000 个字符。推荐的角色提示只写职责，原来夹在里面的原则和语气移进了默认 harness；未改过的角色提示行随推荐版升级，改过的保留，并新增 `reviewer` 行
- **模型、effort 与环境变量**：模型和 effort 都属于 Agent Profile（内置 `claude-code/opus`；effort 可选 `low`、`medium`、`high`、`xhigh`、`max`，不设就不传），分层设置里没有单独的 effort；另有最多 50 个非机密的环境变量。四类 agent 都传 `--model`（Settings → Roles 里该角色选的 Agent Profile 优先），Profile 带 effort 时传 `--effort`；环境变量加在子进程的允许名单之上（`looper/child_env.py`），名称须为 `[A-Z_][A-Z0-9_]*`，名称里带 `KEY`、`TOKEN`、`SECRET`、`PASSWORD`、`CREDENTIAL` 的拒收（值会显示在页面上，这只是防手滑，不是安全边界）。这些改动对下一次 Worker、Reviewer 运行生效；常驻的 Manager 和 Planner 在下一个 turn 比较启动命令、提示哈希、环境变量哈希和插件库哈希，变了就用 `--resume` 重启
- **插件与 skill（能力目录与安装，RFC 决策 7、9）**：agent 加载的插件和 skill 先进**目录**，再**安装**才生效（`looper/agents/library.py`、`looper/agents/catalog.py`）。进库来源目前有两种：Settings → Skills & MCP 的「Import from this machine」（之后是「Re-import」）只读地读取本机 Claude Code 配置（`$CLAUDE_CONFIG_DIR`，否则 `~/.claude`）里启用的插件（整个导入，连同其 skill、agent、命令和 hook）和 `skills/` 下的个人 skill，不读个人 hook、MCP、权限和记忆；以及项目里写的 skill（见下一条）。数据库是事实来源：`library_items` 存条目（类型、名称、来源 `origin`、所属项目、描述、版本、文件哈希、大小），`library_files` 存文件，`library_installs` 存安装（范围 `global` 或某个项目、角色是 manager、planner、worker、reviewer 的非空子集、启用开关；项目范围不含 manager，项目写的 skill 只能装在项目里）。重新导入只动从本机导入的条目：替换内容变了的、保留它们的安装，新条目不安装，本机已没有的连同安装删除。上限照旧：单个文件 2 MiB、二进制文件和指向条目外的链接不导入，单个条目 32 MiB 或 5000 个文件，整个库 128 MiB。每次运行加载启用的、含自己角色的全局安装和所在项目的安装（同一条目只加载一次），在 runtime root 的 `.local/library/<sha256>/` 下取只读副本，每个插件一个 `--plugin-dir`，项目写的 skill 链接进生成的 `project` 插件（`project:<skill>`），其他 skill 链接进 `personal` 插件（`personal:<skill>`）；这组参数由 `claude_cli.library_args` 统一生成、随启动参数下发。每次运行在 `metadata.library` 记下角色、项目、每个条目的插件和范围以及整组的哈希。**升级时已导入的条目一律不安装**，升级后不再加载，直到在 Settings 或项目页安装。代价照旧是上下文：3 个插件加 104 个个人 skill 全装时，Opus 上一次最小的 `--print` 运行首个请求从 15,674 token 增至 29,114 token
- **项目知识**：项目可以挂载大块参考资料，Planner、Worker、Reviewer 按需读取，不塞进 prompt（`looper/agents/knowledge.py`，RFC 第 6 节、决策 3）。每篇文档有标题、必填的一句话摘要和来源：手动录入（`text`）、上传文本文件（`upload`，JSON 里用 base64 传）、引用项目默认目录里的文件（`path`，存相对路径，实时读取）；不支持 URL。录入和上传的内容存进 `project_documents`；不是 UTF-8 或含 NUL 字节的内容按二进制拒绝；引用的路径保存时必须存在、是普通文件、是文本，且跟随链接后仍在默认目录里，`..`、目录外的绝对路径和指向目录外的链接都拒绝。上限（超限返回 400 并写明上限）：单篇 2 MiB；每个项目 100 篇、存储内容 50 MiB（引用路径不计入）；拼出的索引 4,000 个字符。同一项目的增删改在持有项目行锁的事务里做，并发新增不会一起越过上限。每次运行（Manager 除外）读取项目的文档：录入和上传的文档一起写成只读文件，每组文档一个目录，按文件名和内容的哈希命名：`<runtime_root>/.local/projects/<project_id>/knowledge/<组哈希>/<文件名>`（重名的加 `-2`、`-3`）；L3 在背景之后加 `## Project knowledge` 索引，每个目录写一次（`In <目录>:`），其下每篇一行 `- <标题>: <摘要> (<相对该目录的路径>)`，已不存在的引用文件标为 `(missing: <路径>)`（Claude Code 只按工作目录解析相对路径，不按 `--add-dir` 解析，所以由 agent 拼接）；启动参数用 `--add-dir` 挂载这组文档的目录，项目有引用路径且任务目录不是项目目录时也挂载项目目录。这组参数由 `claude_cli.knowledge_args` 生成、随 `Launch` 下发，三类 agent 不会不一致。改动立即生效：下一个 Worker、Reviewer 读到新索引，常驻的 Planner 下一轮因索引或挂载目录变化用 `--resume` 重启；引用文件的内容 agent 打开时才读，改文件不需要重启。`prompt_layers.project` 记下索引的 `knowledge_sha256` 和文档数 `knowledge_documents`，读不到时记 `knowledge_error` 并照常运行。索引每行只带相对路径，篇幅短的文档先到 100 篇的上限（原来每行带约 150 个字符的绝对路径，15 到 25 篇就占满索引）
- **项目 skill**：项目可以写自己的 Claude Code skill，不往项目目录里写任何东西（`looper/agents/project_skills.py`，RFC 第 6 节和决策 9）。每个是一个来源为 `project`、属于这个项目的目录条目（删项目时连带删除）：名称（小写 slug，在项目写的 skill 里唯一）、一行描述和一个 `SKILL.md`（frontmatter 由名称和描述生成，正文不带 frontmatter）。写好后自动安装到本项目，给 Planner、Worker、Reviewer；也可以安装到其他项目，不能全局安装。所有项目 skill 都在 `project` 插件里，Claude Code 里叫 `project:<名称>`，所以同一个项目里不能有两个同名的项目 skill（安装、新建、改名时冲突返回 409）。上限（超限返回 400 并写明上限）：名称 64 个字符、描述 1,024 个字符、正文 64 KiB、每个项目写 20 个。同一项目的增删改持有项目行锁。M4 的 `project_skills` 表在升级时等价迁入目录（同样的 id、项目、名称、描述、三个任务角色和启用状态）后删除
- 背景改了立即生效：系统提示每次构建时都通过任务读当前项目（任务移到别的项目后读新项目）。Planner 每个 turn 重建系统提示，变了就用 `--resume` 重启它的 Claude；之后启动的 Worker 和 Reviewer 用新背景；已经在跑的 Worker 不受影响。第一次用上背景时 activity 记一条 `Project background applied (N chars)`，Planner 的背景变化或被清空时再记 `changed` 或 `removed`，不写入原文
- 背景只是参考信息，读不到不影响执行：Worker 和 Reviewer 读项目失败（数据库出错、找不到项目）时照常执行，只是不带项目段，并记一条 `Warning: the project background was unavailable ...` 的 error activity；Planner 读失败时沿用上次读到的项目，并写一条警告日志
- 新建任务时，要么选一个已有项目（`project_id`），要么在同一个请求里新建项目（`project`），两者必须且只能给一个。新建项目和任务在同一个数据库事务里完成
- 任务的工作目录：显式给了就用它（展开 `~`，必须是绝对路径）；没给就用项目的默认目录；两者都没有就拒绝创建。系统仍然没有全局默认目录
- 还有任务的项目不能删除，要先把任务移走或删掉
- 通过聊天创建任务（Web、Lark、Telegram 都经过 Manager）：Manager 每次发给 Claude 的消息开头附上现有项目列表（名称、默认目录、截到 80 字的描述），任务 JSON 带 `"project"`。没有项目名就先问用户；名称忽略大小写匹配已有项目；没有同名项目就新建一个，默认目录取这个任务的目录，并在回复里说明。缺目录时 Manager 会问，不会自己选
- 升级后第一次启动时，已有任务按工作目录各建一个项目，名称取目录最后一段（`''` 和 `/` 记为 `default`），较早的目录用原名，之后忽略大小写重名的依次加 `-2`、`-3`……

### MessageEnvelope（消息信封）

所有 Agent 间通信使用统一的 MessageEnvelope 协议：

- `correlation_id`：端到端请求追踪
- `message_type`：17+ 种消息类型覆盖完整生命周期
- `source` / `target`：AgentAddress 标识发送/接收方
- 全量 JSONL 日志保证崩溃恢复

### Planner 与 Reviewer 策略

每个 Task 只有一个 Planner，它是一个常驻的 Claude Code 进程（和 Manager 共用 `ResidentClaude`）：第一个 turn 时在任务目录里启动，每个事件喂一个 stream-json user turn，任务结束或服务停止时退出。Planner 和所有 agent 一样开放全部工具、跳过权限确认（不加载 MCP），可以读代码、运行无害的命令来做规划和判断结果；推荐的 role prompt 要求它不亲自修改文件，改动都作为步骤交给 Worker 完成，每次执行仍是一个独立进程。

- **谁来决定**：Planner 的 Claude 做判断，代码校验后执行。每个事件一个 turn，依次处理：
  - `[PLAN]`：收到 `TASK_REQUEST` 时把需求拆成若干步骤（至少 1 步，不设上限），每步有 `id`、`instruction`、`acceptance_criteria`、`depends_on` 和 `review`（是否必须由独立 Reviewer 通过）
  - `[DECISION]`：每个 Worker 结果、每个 Reviewer 结果之后各一次
  - `[CHAT]`：用户发来消息时回复，并最多做一个动作：`none`、`forward`（把文本转给正在执行某一步的 Worker）、`add_steps`
- **五种决定**：
  - `accept`：只有结果可以接受时才允许，即 Worker 完成且这一步不需要验收，或 Reviewer 通过
  - `review`：只能在 Worker 成功之后；另起 Reviewer，它拿到这一步的 instruction、Worker 结果和验收标准
  - `retry`：同一步派给一个新的 Worker，反馈附在 instruction 后面；每步最多重试 2 次
  - `replan`：替换所有还没开始的步骤，已开始的不能改；当前步骤结果可以接受就算 verified，否则作为 skipped 丢弃
  - `fail`：任务失败，附上原因
- **什么时候必须验收**：计划里标了 `review` 的步骤，或者被决定送审过一次的步骤，必须有一次通过的 Review 才能 accept，重试之后也一样
- **Worker 怎样才算完成**：三个条件都满足才算，任何一条不满足，这一步都判失败：
  - Claude 正常结束（`result` 事件的 `subtype` 为 `success`，达到最大轮数不算）；
  - 最后一条消息以 JSON 报告结尾，且其中 `status` 为 `completed`；
  - 报告里 `changed_files` 列出的文件都存在，`deleted_files` 列出的文件都已删除。
- **Reviewer**：必须给出布尔类型的 `passed`，纯文本不算通过
- **Worker 和 Reviewer 的提示怎么分**：会话期间不变的内容放系统提示（以 `--append-system-prompt-file` 传入），其他 agent 的产出放 stdin 上的第一个 user turn。系统提示依次是 harness（项目的 Worker 覆盖，没有就用系统默认；Reviewer 跟随 Worker）、角色提示（Worker 用 `worker` 行，Reviewer 用 `reviewer` 行，为空或读不到时用默认值）、项目段、任务段（`## Task`），最后是 `WORK_CONTRACT`（这一步的规则和上面的 JSON 报告格式）或 `REVIEW_CONTRACT`（验收的规则和 `passed` 结论格式）。Worker 的任务段先给整体任务需求作背景，再给这一步的标签、instruction、工作目录、目标文件、验收标准、验证命令，重做时加上第几次和之前的反馈；Reviewer 的任务段是整体需求加上被验收步骤的 instruction 和验收标准。Worker 的 user turn 只有一句开始提示和所依赖步骤的报告（summary、改动的文件）；Reviewer 的 user turn 是被验收的 Worker 报告（summary、改动和删除的文件），作为待核对的数据，不进系统提示。运行中转来的消息（用户聊天、Planner 纠偏）仍是 user turn，不重复契约。`worker`、`reviewer` 行每次运行各读一次（角色提示、`model`、`timeout_seconds`、`max_turns`）
- **回复契约**：每次回复以且只以一个 ```` ```json ```` 代码块结尾，由 `planner_protocol.py` 用类型化的 dataclass 和枚举严格校验：不允许未知字段，step id 唯一，`depends_on` 只能指向已知步骤且无环，至少 1 步（步骤数不设上限，花费由任务花费上限和超时兜底），决定必须在当前允许的范围内，重试不超限，replan 不能动已开始的步骤。不合规的回复有一次修复 turn，提示里写明错在哪里
- **兜底**：
  - 规划仍然失败（修复后仍不合规、Claude 出错、超时、无法启动）：任务失败（fail-closed），原因写进 `tasks.error` 和 activity，不会退回成单步执行
  - 决策仍然失败：按这一步自己的结论处理（Worker 的 fail-closed 结论，或 Reviewer 的结论），不另起 Reviewer，并记一条 `Warning: the Planner could not decide ...` 的 error activity
  - 聊天 turn 失败：把错误回给用户，不做任何动作
  - Claude 进程中途退出：这个 turn 失败，下一个 turn 用 `--resume <session_id>` 起新进程，session id 存在 Planner 的计划文件里
- **结果**：完成任务的那个决策必须带 `final`（交付了什么、怎么用、验证证据、遗留问题），代码按字段写成带小标题的 `tasks.result_summary`；Planner 没能作出决策、由步骤自己的结论收尾时，用最后一个 accept 的 summary 或自动生成的逐步摘要。任务失败时 `tasks.error`、被停止时 `tasks.result_summary` 是代码写的收尾说明（为什么结束、做完了什么、没做完什么）
- **进度**：决策回合和巡检回合的回复带 `progress`（完成了什么、正在做什么、下一步、风险、预计还要多久），代码存为任务日志的 `progress` 条目，不另加回合；任务页的 Progress 栏显示最新一条和历史，任务结束后最上面是总结或收尾说明
- **配置**：`role_configs` 的 `planner` 行每个 turn 读一次。`system_prompt` 是可编辑的角色提示，代码在前面放 harness，在后面接上项目段、任务段（任务 id、项目名和简介、工作目录、任务需求）和回复契约；每个 turn 的消息只带变化的内容（计划进度、结果、聊天、监督观察），不再重复任务需求；`timeout_seconds` 限制每个 turn（默认 1200 秒，0 表示不限），超时的 turn 失败并杀掉 Claude；`max_turns` 大于 0 时传 `--max-turns`，`model` 有值时用它，否则用 Settings 的默认模型。命令、系统提示的哈希或 Settings 环境变量的哈希变了（包括项目背景、harness、模型变了），下一个 turn 用 `--resume` 重启 Claude，并用新的系统提示（`--system-prompt-snapshot off`，否则 Claude Code 续接时沿用会话第一次请求的旧提示）。数据库里还是旧默认提示的会在启动时换成新默认，改过的保留
- **记录**：每个 turn 都会产生 Claude 费用，各记一条 `llm_records`（agent_id 为 `planner-<task_id>`，带这个 turn 自己的花费和进程 `pid`）；决定以简短摘要写进 activity。Manager、Planner、Worker、Reviewer 的每次运行都在 `llm_records.metadata` 记下 Looper 追加的系统提示（`system_prompt`）、它的 `system_prompt_sha256` 和各层来源 `prompt_layers`（harness 的来源与哈希、角色、项目、任务、契约、隔离参数版本），项目层还记下知识索引的哈希和文档数，以及运行时拿到的仓库说明文件（`project_instructions`：哪个文件、由运行时自己读还是 Looper 放进系统提示）、`model_choice`（请求的模型、来源、effort）、Settings 环境变量的名称（值只记哈希）和加载的插件库条目（`library`），`metadata.command` 仍是完整 argv；系统提示文件按哈希存在 runtime root 的 `.local/prompts/` 下，只写一次。会话历史页的每条运行有可折叠的「System prompt」段，标题显示长度、短哈希和 `isolated` 标记，展开后先逐层列出来源（harness 来源、角色是推荐版还是改过的、项目和背景版本、仓库说明文件、任务、契约），再是模型及其来源、环境变量名称，最后是原文；不含 Claude Code 内置的系统提示。另有可折叠的「Plugins & skills」段，标题显示加载了几个插件、几个 skill 和库的短哈希，展开后逐条列出名称和版本哈希。Chat 页的 Planner 和 Worker/Reviewer 视图复用同一个组件
- **不限权限**（RFC 决策 8）：四类 agent 都开放全部工具、跳过权限确认。这个参数只在一处定义（`claude_cli.permission_args`，即 `--dangerously-skip-permissions`），由 `agent_settings.Launch.args` 和插件库参数一起放进每个 agent 的启动参数，四类 agent 不会不一致；启动命令里不再有 `--tools`、`--allowedTools`、`--permission-mode`。职责边界改由 role prompt 和代码契约约束：推荐的 Planner role prompt 写明它负责规划和决策、不亲自修改文件，具体改动都作为步骤交给 Worker。Manager 因此能在本机执行任何命令，所以飞书、Telegram 渠道必须配置发送者白名单（见「接入渠道」）。用 Claude Code 2.1.285 核实：`--print` 加隔离参数和 `--plugin-dir` 时，init 事件的 `permissionMode` 为 `bypassPermissions`，Bash、Write 和声明了 `allowed-tools` 的插件 skill 都不再被拒绝；隔离用的 `--settings` 不影响权限
- **不加载操作者的个人配置**：四类 agent 的启动命令都带同一组隔离参数（`claude_cli.isolation_args`）：`--setting-sources project`、`--strict-mcp-config`，以及 `--settings` 里的 `autoMemoryEnabled: false` 和 `claudeMdExcludes`（排除工作目录所在仓库以上各级目录的 `CLAUDE.md`、`.claude/CLAUDE.md`、`.claude/rules/`、`AGENTS.md`、`.claude/AGENTS.md`，以及 `~/.claude` 下的用户记忆）。agent 只看到 Looper 拼装的内容和项目仓库自己的 `CLAUDE.md`（仓库没有 `CLAUDE.md` 时是它的 `AGENTS.md`；Codex 和 OMP 怎么看到仓库的说明文件见 [Agent 系统架构](architecture/agent-system.md) 的 `project_instructions`）；操作者的 `~/.claude/CLAUDE.md`、用户设置、hook、个人 skill、插件、自定义 agent、输出风格、MCP 和自动记忆都不加载，登录不受影响；插件和 skill 只经由上面的插件库进来。核实过程见 [Agent 系统架构](architecture/agent-system.md#what-an-agents-claude-code-loads)

### 花费与上下文

长程运行的成本和上下文增长都可以看到（RFC 第 8 节，M2；`looper/agents/run_usage.py`）。每次运行（`llm_records`）记录以下内容：

- **自身的花费和 token**：`cost_usd`、`input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_creation_tokens`。Claude Code 在每个 `result` 里报告会话的累计值：`total_cost_usd` 和 `modelUsage`，后者覆盖所有请求，包括压缩时的摘要请求和子 agent 的请求。一次运行自己的份额是累计值的增量。`result.usage` 只算本轮主循环的请求，漏掉了压缩和子 agent，所以不用它（只在没有 `modelUsage` 时兜底）。
  - 新建 Worker 和 Reviewer 一次运行就是一个进程，增量就是进程的累计值。Claude Code consult 从其他运行的会话 fork，其 result 包含历史累计用量，因此只累加本次流中的请求，按 message id 去重、按启动时冻结的价格计费；独立 `--resume` 的 Worker/Reviewer 同样处理。consult 的预算检查使用该运行记录的成本，用量或价格未知时不回退到历史累计值。
  - Manager、Planner 的每个 turn 减去上一个 turn 结束时的累计值。用 `--resume` 起的新进程会接着会话原来的累计值报告：已核实，一个已花 $0.01046 的会话续接后，第一轮报 $0.01279，其中本轮只花了 $0.00232。所以会话的累计值和会话 id 存在一起：Manager 存在 `session.json`，Planner 存在计划文件。续接时以存下的值为起点；会话因为无法续接被丢弃时，累计值一起清零。
  - 修复前，续接后的第一轮会把整个会话以前的花费再记一遍。重启服务、改 prompt 或设置导致进程重启，都会触发这个问题。
- **结束时的上下文规模**（`context_tokens`）：本轮最后一个主循环请求的 prompt 大小，即 input + cache read + cache creation，不算子 agent 的请求。
- **上下文压缩**（`compactions`）：Claude Code 每次压缩（自动的，或以 user turn 发送的 `/compact`）都会输出一个 `system/compact_boundary` 事件。每次压缩记一项 `{trigger, pre_tokens, post_tokens, duration_ms}`；没有压缩时为 `[]`，M2 之前的记录为 null。

读取方式：

- `GET /api/tasks/<id>` 和 `GET /api/tasks` 的每个任务都带 `cost`：总额 `cost_usd`、`runs`、`running`（还在跑，花费未知）、`unpriced_runs`（结束了但没报花费）、`by_role`（planner、worker、reviewer 各自的 `cost_usd` 和 `runs`）；`by_model`（每个模型一行：`model`、`runs`、`running`、`unpriced_runs`、`interrupted_runs`、四种 token 之和 `input_tokens`、`output_tokens`、`cache_read_tokens`、`cache_creation_tokens`、`cost_usd`，没有一次运行有花费时为 null；花费加起来等于 `cost_usd`）；`manager_by_model`（同样形状的行，Manager 记录时带这个任务 id（消息关于这个任务）、或工具调用只指向这一个任务的 turn，不算进任务的 `cost_usd`、`by_role`、`by_model` 和任务的花费上限；涉及多个任务或没有任务的 turn 不归任何任务）。定时任务的运行还在进行时，其花费按同样口径统计该任务已发生的花费，不含 Manager。
- `POST /api/v1/runs/usage {agent_id, turns?}` 给出一个 agent 的数据，例如 `manager`、`planner-<task_id>`：
  - 总花费、运行数、压缩次数；
  - 按会话和按 UTC 日的花费；
  - 最近 N 个 turn（默认 100）各自的上下文、花费和压缩，以及最新的上下文规模。

---

## 消息流

### 完整请求链路

```
1. 用户发消息 → Channel Adapter
2. Adapter 转换为 USER_MESSAGE → Bus → Manager
3. Manager 调用 Claude Code 理解意图
4. Manager 发 TASK_REQUEST → Bus → TaskRouter，TaskRouter 创建 ready 的 Task；
   任务的项目还不存在时，先由代码问用户确认新建，确认后才建项目和任务。
   Manager 的回复附上代码生成的任务配置，并问是否现在开始（群聊里只问是否开始，不附配置）
5. 用户开始任务（聊天里说「开始」，Manager 输出 `task_start`；或在 Tasks 页面点 Start）→ TASK_START →
   TaskRouter 按项目并发上限创建 Planner 实例
6. Planner 启动常驻 Claude，[PLAN] turn 拆出步骤，发 TASK_ACCEPTED
7. Planner 按依赖顺序发 WORK_ITEM → Bus → WorkerPool（就绪的步骤一次全部派出，同时运行多少个只由项目的 Worker 并发上限决定，默认每个项目 16 个）
8. Worker 子进程执行，返回 WORK_RESULT
9. Planner 的 [DECISION] turn 决定 accept / review / retry / replan / fail；
   review 时另起 Reviewer（VERIFY_REQUEST → VERIFY_RESULT），之后再决定一次
10. 所有 Step 完成 → Planner 发 GOAL_STATUS(completed) → TaskRouter，写入 tasks.result_summary
    （任务失败时发 GOAL_STATUS(failed)，写入 tasks.error）
11. TaskRouter 转发给 Manager → Channel → 用户
12. TaskRouter 停掉 Planner 和它的 Claude 进程
```

### 消息类型一览

| 类型 | 方向 | 用途 |
|------|------|------|
| `USER_MESSAGE` | Channel → Manager / Planner | 用户输入；发给 Planner 的消息由它的 Claude 回复，可以转给正在执行的 Worker 或追加步骤 |
| `AGENT_REPLY` | Manager / Planner → Channel | 回复用户 |
| `TASK_REQUEST` | Manager → TaskRouter | 创建 ready 任务 |
| `TASK_START` | HTTP / Manager → TaskRouter | 开始 ready 任务 |
| `TASK_ACCEPTED` | Planner → TaskRouter → Manager | 任务已接受 |
| `TASK_CANCEL` | Manager → TaskRouter → Planner | 取消任务 |
| `GOAL_STATUS` | Planner → TaskRouter → Manager | 进度/结果 |
| `WORK_ITEM` | Planner → Worker | 派发执行 |
| `WORK_RESULT` | Worker → Planner | 执行结果 |
| `VERIFY_REQUEST` | Planner → Reviewer Worker | 验证请求 |
| `VERIFY_RESULT` | Reviewer → Planner | 验证结论 |
| `WORKER_INPUT` | Planner → 运行中的 Worker | 转给 Worker 的用户消息，作为它的下一个 user turn |
| `WORKER_INPUT_RESULT` | WorkerPool → Planner | 是否送达 |
| `STATUS_UPDATE` | Manager → Channel | 流式状态 |
| `HEARTBEAT` | System | 健康检查 |
| `AGENT_LIFECYCLE` | Supervisor ↔ Manager | 生命周期事件 |

---

## 接入渠道

loopercli（别的 coding agent 用的命令行）经 Web 聊天的同一条路径和管家对话，管家看到的渠道行是 `Channel: loopercli, client "<名称>"`。

Web 始终开启。Telegram 和 Lark 默认内置，不需要任何启动参数：在控制台 **Settings → Channels** 启用并编辑配置，配置存进数据库 `channel_configs` 表。服务启动时读取一次，改完配置要重启 `looper serve` 才生效。

**发送者白名单**（RFC 决策 8，`looper/agents/channels/allowlist.py`）：Manager 能在本机执行任何命令，所以 Telegram 和飞书只把白名单里的发送者的消息交给 Manager。不在名单里的消息不会到达 Manager：只记一条日志（渠道和发送者 ID，不含消息内容），不回复。白名单为空或格式不对的渠道不启动，启动日志和 Settings → Channels（接口的 `start_problem`）写明原因。每个名单最多 100 个 ID；接口逐个校验，按 JSON 数组保存，格式不对返回 400 并指出第一个错误的 ID。Settings → Channels 的每个渠道有「Allowed senders」列表，可以增删，输入时就校验格式，空行和重复会标出。Web 渠道不受影响：接口只接受本机访问。

渠道的密钥存在它自己的 Settings 字段里（存在数据库中），或放在服务的环境里（`looper service install --env NAME`）。某个渠道启动失败只记日志，不影响 Web 控制台。

**每个管家可以有自己的机器人**：`channel_configs` 的每个 Telegram / 飞书行是一个机器人，一个运行器、一个管家（`manager_id`，添加时定下，不能改）；内置的三行（`channel-telegram`、`channel-lark`、`channel-lark_bot`）属于默认管家。Settings → Channels →「添加机器人」可为任何管家加 `channel-<type>-<n>`，凭据只在控制台录入（存 `channel_secrets`，日志里打码，添加的机器人不读环境变量，lark-cli 机器人要写 profile）；同一个机器人不能加两次（409）。线程 id 是 `<channel_id>:<chat_id>`（内置行仍是 `<type>:<chat_id>`），归它的管家；管家停用时它的机器人回复「已关闭」，有机器人的管家不能删除。任务结束、等待与并发通知、关卡消息按渠道 id 投递，即任务来自的那个机器人；定时任务的通知和控制台任务的关卡聊天只走内置行。机器人的改动重启后生效；配置导出只带内置的三行。

### Web

- 控制台 Chat 页
- 左上角列出所有 agent（`POST /api/v1/operator_chat/targets`）：默认 Manager 和每个启用的场景管家（在这个 agent 列表里选一个管家，就和它对话，各有各的会话和线程），以及最近 30 个任务。每个任务下有它固定的一个 Planner，和每个步骤各自独立的 Worker（做了验收的步骤还有 Reviewer）。已经结束的任务和 agent 也列出来，可以查看消息
- 能发消息的只有 Manager 和运行中任务的 Planner。发给 Planner 的消息由它的 Claude 回复（一个 `[CHAT]` turn），Claude 可以把消息转给正在执行某一步的 Worker，作为它的下一个 user turn，也可以给计划追加步骤；Worker 已经结束的，这条消息留到这一步的决策 turn 给 Claude 看。事件按到达顺序处理，正在跑别的 turn 时发来的消息会排在它后面；任务还没有计划或已经结束时，消息不经过 Claude，直接回复。选中 Planner 时，旁边折叠显示它最近 10 次 Claude 运行。Worker 和 Reviewer 只读，页面显示它的完整运行记录
- `POST /api/v1/operator_chat/send` 发送消息，`target` 指定对话对象，返回 `correlation_id`
- 输入框在管家回复期间照样能用：
  - 回复期间按 Enter，消息进入输入框上方的暂存区（最多 20 条），不发出。回复正常结束（`answer.final` 的 `outcome` 为 `answered`）后，暂存的消息用空行连成一条消息发出一次；回复出错、被停止或在等用户确认时不发，暂存的消息回到输入框里。暂存区按聊天存在 `sessionStorage`，刷新页面不丢。默认管家在当前回复支持按条中途并入（`operator_chat.turn` 返回 `can_steer` 为真）时，控制台 Chat 页和 Work 页的管家输入框还支持按 Ctrl+Enter（macOS 另认 ⌘+Enter）或点击「立即并入」按钮，把暂存区和输入框按原有顺序连成一条，以 `delivery: "steer"` 立即发出并尝试并入当前回复；用户气泡依次显示「并入中…」「已并入本轮」或「排队中」（未收到最终回复即断流时提示重发），Stop 仍指向原回复。`can_steer` 为假（开关关、非默认管家或运行时不支持）时隐藏提示与按钮，按 Ctrl/⌘+Enter 保留草稿并提示原因；规划者、任务对话和工作草稿不提供按条并入，按键和提示不变。空闲时 Enter 与 Ctrl/⌘+Enter 均正常发送
  - ↑（光标在第一行、没有选中文字）或暂存区的 Edit 按钮把暂存的消息拉回输入框，排在已输入文字之前
  - 暂存区为空时，↑、↓ 翻看这个线程里用户自己发过的消息（最近 100 条，相邻重复合并）；Esc 或翻到底的 ↓ 回到原来输入的文字
  - 停止管家当前的回复：回复期间按 Esc，或点输入框为空时代替发送的 Stop 按钮（`POST /api/chat/stop`），也可以直接发 `/stop`。排队中还没开始的消息也能停（页面上撤回）。刷新页面后用 `GET /api/chat/turn` 判断回复是否还在跑。规划者的聊天有暂存和历史，没有 Stop
  - 触屏上没有方向键和 Esc，靠按钮：Queue、Stop、Edit（默认管家回复支持中途并入时另有「立即并入」），点击区域不小于 44 px；触屏上的历史翻看暂未提供
- 任何渠道发来的消息只要正好是 `/stop`（去掉首尾空白，不分大小写），就停止管家正在回答这个聊天的那一轮：它不进管家的消息队列（不然要等被停的那一轮结束才轮到），由 Looper 自己回复，不交给 Claude。被停的一轮记为 `interrupted`，保留已输出的文字、已花费的用量和会话；下一轮开头有一句 `[Looper]` 说明用户停止了上一次回复，工具调用不会撤销；这一轮里等用户确认的操作作废。`/stop` 停这个聊天正在答的和排队的所有消息；模型没看到就被停的消息不产生运行记录，下一轮带一句「用户撤回了一条消息」的说明。History 上被停的一轮状态显示 `interrupted`。停止时的阶段和中断方式记在 `metadata.user_stop`，界面不列出；花费未知时 `cost_usd` 为 null，卡片不把它显示成 0。停止之后迟到的工具调用一律拒绝，常驻运行时上和这一轮流里对不上的写调用也被拒绝（`not_this_turn`）。整个停止功能仍在 `chat.stop_enabled` 后面（默认关）；关着时工具调用的轮次绑定只观察不拒绝，每次不一致记一条 `turn binding mismatch` 警告并计入 `POST /api/v1/system/status` 的 `turn_binding`
- 选中 Manager 时，左侧按渠道（Dashboard chat、Lark、Telegram）列出它的对话（`POST /api/v1/operator_chat/sessions`，不含 Planner 线程），每条显示最后一条消息的开头和时间；选网页对话就接着在那个线程里聊，选 Lark 或 Telegram 的对话只读显示历史，没有输入框。窄屏时列表收进标题栏的按钮里。每个对话只取最新的 200 条消息（`POST /api/v1/operator_chat/messages`），更早的不翻页
- 默认管家的聊天标题栏可切换主会话和命名会话。切换器里的「New named session」保留现有会话并打开新会话，支持改名、归档和恢复。每条命名会话有自己的历史与 Agent Profile。
- Looper 处理正好是 `/new` 的消息（去掉首尾空白，不分大小写），停止当前会话的常驻运行时并清除保存的运行时会话。下一条路由到该会话的消息会开启新的运行时会话，重置记成一次运行。聊天标题栏的「Reset session」面板提交 `/new`，选择了 Agent Profile 时同时发送 `new_session_profile_id`；`/new` 会清除原来的选择。
- Manager 聊天顶部的「Agent:」控件显示这个会话现在用的 Agent Profile 和来源（「this session」或「Settings」），下拉框切换它（`GET /api/manager/session`、`PUT /api/manager/session/profile`，与对话里的 `/profile` 同一条路径，「Follow Settings」即 `/profile 0`）。运行时或 provider 变了、切换之后要开新会话（先让当前会话写交接）时，先用 `confirm()` 说明；同一运行时和 provider 的切换直接续接，不确认。生效的 Profile 不能启动时，控件下面显示原因（`problem`）；列表里不能服务 Manager 的 Profile 置灰并带原因
- 花费与上下文的展示：
  - 任务列表的每一行都显示任务目前的花费。
  - 任务详情的 Overview 有一张「Cost」卡片，显示总额和运行次数。下面的「Cost by agent and model」列出 Planner、Workers、Reviewers 各自的运行次数、花费和占比，有房间 consult 时再加上 Consults，并注明还在跑的运行和没有报出花费的运行；下面（很宽的屏幕上在旁边）的「By model」表按模型列出运行次数、输入、输出、缓存读写 token（简写，如 1.23M）、cache hit 和花费。cache hit = cache_read / (input + cache_read + cache_write)，只对输入、缓存读写计数均完整的运行求和计算；没有运行上报完整计数时显示「–」，提示「this runtime does not report cache usage」，仅部分运行上报时提示「partial」及覆盖的运行数。没有花费的模型显示「–」，各行加起来就是任务的花费。Manager 记录时带这个任务 id（消息关于这个任务）、或工具调用只指向这一个任务的 turn 单独成行（「Manager · 模型」），注明不算进任务的花费和任务的花费上限；涉及多个任务或没有任务的 turn 不归任何任务。
  - Manager 和 Planner 的历史页开头是「Context & cost」：
    - 最新的上下文规模、压缩次数、总花费和 turn 数；
    - 最近 100 个 turn 结束时上下文的折线，按最小值和最大值缩放，发生过压缩的 turn 画一条虚线；
    - 压缩清单（第几个 turn、时间、触发方式、压缩前 → 压缩后）；
    - 一张可展开的 turn 表。
  - 每张运行卡片显示这次运行自己的 token（未缓存输入、缓存读、缓存写、输出）、cache hit（与模型表使用同一公式；无用量或计数不完整时显示「–」，缓存计数缺失时提示「this runtime does not report cache usage」）、结束时的上下文 `ctx`、`compacted` 标记和自身花费。模型请求行的 prefix reuse 单独表示相对上一次 prompt（system、tools、messages）未变的前缀占比，按 4 bytes/token 估算；它不代表 provider 的缓存命中，缺少前一次 prompt 或前缀证据时不显示。记录里的压缩事件显示为一行。`result` 那一行的金额标为 `session total`，因为那是 Claude 报告的会话累计值。
- SSE `POST /api/v1/operator_chat/reply_events` 按 `correlation_id` 接收实时响应，`POST /api/v1/operator_chat/thread_events` 按 `session_id` 接收对话中的自主消息
- 页面结构：左侧栏在所有页面共用，宽屏（`lg` 及以上）顶部有折叠/展开按钮，折叠后收窄为仅保留图标的窄栏（每个图标保留 `title` 与 `aria-label`、角标计数和当前页高亮，键盘可达；状态按浏览器记住于 `looper.sidebar.collapsed`，存储不可用时仍可在当前会话内切换）；窄屏保持抽屉式侧栏不变。左侧栏顶部始终是 Dashboard、Work 工作台、Tasks、User Gates、Schedules、Message stream、Memory 记忆（开启对应开关时在 Tasks 后显示 Ledger 账本、底部显示 Intents 意图；旧地址 `#chat`、`#todo` 自动跳转到 `#work/manager`，`#chat?target=planner-<task_id>` 跳转到 `#work/task/<task_id>`），中间是项目列表，底部是可折叠的 **Settings** 分组（打开某个 Settings 页时自动展开，折叠状态按浏览器记住），每个子页一个地址 `#settings/<page>`：
  - **LLM Providers**（`providers`）：provider 列表和预设、API key（打码）、base URL、带价格和 background model 的模型目录、额外环境变量、并发上限；
  - **Agent Runtimes**（`runtimes`，只读）：每种运行时类型一张卡片（Claude Code CLI、Codex CLI、OMP CLI、Model API (SDK)，以及标为 planned 的 Claude Code SDK、OpenAI Agents SDK），写明类型（CLI/SDK）、是否检测到、路径、版本、能力、能跑哪些角色、安装提示和「Re-detect」；CLI 按服务的 PATH 自动检测，Model API 按 Python 包检测，检测成功时路径栏显示「Runs inside looper serve」，未检测到时显示重装 Looper 的探测错误。运行时内置，不能在界面上新增、修改或删除。以前手动注册、仍有 Agent Profile 在用的运行时显示为「custom (legacy)」。页面下方另附实验性的 **DSH 本地插件** 卡片（带 Experimental / 实验标记）：包含实验开关（经服务端确认后切换）、CLI 登记命令（`loopercli dsh-plugins register --source … --operator-token-file -` 与 `loopercli confirm …`）以及已登记插件列表（名称、版本、12 位短指纹、注册工具、当前选用版本），支持切换选用版本与卸载（卸载需经服务端确认；若仍有 Profile 引用则行内展示服务端拒绝原因）；
  - **Agent Profiles**（`profiles`）：Agent Profile 是 `agent_profiles` 表的一行（创建、修改、删除和预览接口为 `POST /api/v1/profiles/{create,update,delete,prompt_preview}`；修改传 `{profile_id, fields}`，预览传 `{profile_id, role, project_id?}`；成功为 200 `OpOk.result`，删除被引用项为 409 `conflict`），即运行时 + provider + 模型 + effort（它的运行都用这个 effort）。列表写明每个 Profile 的组成、能跑的角色和被谁使用（系统层、角色层、项目层、项目里的角色层、任务覆盖、Manager 的当前会话）；表单依次选运行时、provider（分组：运行时自己的登录（OAuth），Claude Code 显示 `claude auth status` 的登录状态，Codex 的登录标为即将支持、不可选，OMP 没有；再是协议相符的 API key provider，和跳到 LLM Providers 的「+ New provider」）和模型（provider 有目录时从目录选，否则自由填写）；运行时为 DSH 时额外提供带 Experimental / 实验标记的已登记插件勾选列表（展示版本与短指纹、并附沙箱与模型 API key 风险提示），保存到 `engine_options.dsh_plugins`，非 Worker 角色、agent room 开启、开关关闭等服务端类型化拒绝原因在勾选区域行内展示；内置的 `claude-code/opus` 不能改删，被使用的 Profile 不能删除；
  - **Roles**（`roles`，旧的 `#settings`、`#settings/defaults` 都跳到这里）：标题下一句话按服务端的角色写明有几个角色、各是什么，各角色用共享默认值，除非自己设了，项目还可以再覆盖。下面是一个可折叠列表：先是「Shared defaults」（系统层；界面上凡是说明取值来源的地方都叫 shared defaults），再按 Manager、Planner、Worker、Reviewer 各一行，默认全部收起，可以同时展开多行。收起的一行是摘要，窄屏截断：Shared defaults 写适用于几个角色、Agent Profile、单次花费上限和环境变量个数；角色写名称（显示名不同时附上）、一句职责、生效的 Agent Profile 及来源（shared 或 own），Planner、Worker、Reviewer 再加每个项目的并发上限，停用的标「Disabled」，有未保存修改的标「unsaved」。展开后 Shared defaults 是系统层的表单；角色分两组：「Overrides for this role」是该角色的层（Agent Profile（effort 随它而来）、harness、环境变量、单次花费上限和并发，每项显示当前取值和来源，按钮「Save overrides」），「Role prompt and limits」是角色自己的字段（显示名、max turns、超时、启用、Role prompt，以及一行说明：所有 agent 都开放全部工具、带 `--dangerously-skip-permissions`；按钮「Save prompt and limits」）。收起一行不丢它未保存的修改。`#settings/roles/<role>` 展开该角色并滚动到它，`#settings/roles/shared` 展开 Shared defaults。凡是选 Agent Profile 的地方（Roles、项目页的分层设置、新建任务的按角色覆盖）都用同一个下拉框；界面上 Profile 的名字统一由一个函数生成：Profile 有 effort 且名字不以「 · <effort>」结尾时补上它（迁移建的 Profile 本就叫 `claude-code/opus · xhigh`），摘要不再单列 effort，最后一项「+ New Agent Profile」就地打开同一张表单，保存后选中新建的 Profile；
  - **Skills & MCP**（`catalog`）是目录：条目数、已安装几个、总大小，一行说明条目只在安装的地方加载、升级前导入的条目没有安装；「Import from this machine」或「Re-import」和上次导入的时间、变化与未导入的内容；按名称筛选；插件和 skill 分组列出，各有来源、大小和装在哪里，没有全局安装的可以「Install globally」，有的显示四个角色的勾选框和卸载，项目写的 skill 只能在项目页安装；改动对下一次运行生效；
  - **API clients**（`clients`）：创建、吊销 API 客户端（令牌 `lpc_…` 只在创建时显示一次，只存哈希，只接受本机访问），列出名称、创建与最近使用时间；
  - **Channels**（`channels`）和 **Import / Export**（`transfer`）：原来 Settings 长页上的渠道和「Move to another machine」；Channels 页还可以为任何管家「添加机器人」，添加的机器人可以「删除」（内置的三行只能关闭）。
- **History** 按角色看运行记录（`#history?role=<role>`，角色是 manager、planner、worker、reviewer、processor）：列出该角色记下的运行，展开最新一轮能看到它加载的插件和 skill，以及 `metadata.runtime_catalog.skipped` 里被运行时跳过的条目；没有跳过项时不显示这一段。Settings → Roles 的「Its runs」和管家安装说明都链到这里。旧地址 `#runs` 和 `#runs/<role>` 跳到这里；角色不在这五个里时打开不带筛选的 History。单次运行的详情仍是 `#history/<agent-id>?task=<task-id>`
- **Schedules** 页（`#schedules`）按项目列出所有项目的定时任务，停用的也列出（变暗显示），顶部可按项目和启用状态筛选（两者叠加，记在地址里），每行有启用开关、Run now 和删除（行内先确认「Delete <名称>? Its tasks stay.」，与项目标签页相同）；名称打开这个定时任务的详情（`#schedules/<id>`）：设置、告警、今日花费和它触发的运行历史（默认隐藏没有新内容、上一轮未结束这两类常规跳过，可分页），也可以在这里删除，删除后回到列表；新建和编辑仍在项目的 Schedules 标签页，详情里有链接过去；项目 Schedules 标签页的每行还有 Planner 会话状态：`Planner session: none yet`，或 `Planner session: continuing since <时间>, last used by run <任务名>`（时间用定时任务时区，不显示会话 id，并行定时任务也显示留下的会话）。与启用、Run now 同排的 `Reset Planner session` 按钮用现有 `confirm()`：确认后清掉已存会话，下一轮从新会话开始；进行中的运行留着自己的会话到结束，不能写回。任务页紧挨定时标记，在 `continues_schedule_session` 为真时显示 `continues the schedule's Planner session`
- **User Gates** 页（`#gates`）列出所有任务的关卡，默认只看 Open，可切到 Closed 或 All，还有「Waiting for you only」开关和项目筛选（都记在地址里）；每行链到任务的关卡面板，等你回复的关卡可以直接在行内回答（与 Dashboard 的回复卡片同一个接口）；侧栏 User Gates 项上的徽标是等你回复的关卡数，为 0 或未知时不显示
- **需要你处理（Attention）** 汇总由系统设置 `attention.enabled` 控制（默认开启，显式设为 `false` 时关闭）：独立的 `#todo` 页已下线并重定向至 `#work/manager`，Work 工作台的管家视图旁内置「需要你处理」侧栏（`WorkAttention`）展示 `attention.summary` 汇总（等待回答的关卡、待确认操作、失败的定时任务、待处理意图、账本待办、可能未送达消息、未确认送达的提醒、花费挂起、运行失败挂起等）；Dashboard 状态卡片、User Gates 页与 Ledger 页也分别呈现对应待处理项。对话里本人发 `/todo`、`/todo 知道了`、`/todo 撤销` 以及 `attention.*` / `loopercli attention` 接口保持不变。
- 左侧栏导航下面列出所有项目（任务数，有进行中任务时显示进行中的数量），点击打开项目页 `#projects/<id>`，`+` 新建项目。项目页有五个标签：Overview 列出最近 5 个任务（不含定时任务创建的，链接到按项目筛选的 Tasks 页）、背景、知识和 skill 的数量与摘要、各角色的 Agent Profile、已设置的执行配置；Knowledge 管理文档（展开看正文，编辑标题、摘要和内容或路径，新增文本、上传或拖入文件、引用项目文件，删除前确认）；Skills 列出装在本项目的插件和 skill（本项目的安装可改角色、开关和卸载；继承的全局安装只读，标明在 Settings 里改），从目录安装并选角色，管理本项目写的 skill（展开看 `SKILL.md` 正文，编辑名称、描述和正文，手动新增或上传、拖入 `SKILL.md`，由 frontmatter 填名称和描述、其下的正文填正文，删除前确认）；知识和 skill 的改动立即生效，被拒绝时显示服务端给出的原因；Agent Profiles（`#projects/<id>/profiles`）是这个项目在 Settings → Roles 共享默认值之上的覆盖（Manager 不分项目，链接到 Settings → Roles），和 Roles 页一样是可折叠列表：先是「All roles in this project」（项目层），再是 Planner、Worker、Reviewer（项目里的角色层），默认全部收起；收起时一行写生效的 Agent Profile 及来源（shared defaults、role default、this project、this role in this project）、effort、角色的并发上限，本行设了值时标「overridden here」，有未保存修改时标「unsaved」；展开后先是 Agent Profile 下拉框（带「Remove override」回到继承），再是「More overrides」（harness、effort、单次花费上限、角色的并发上限和环境变量），一个保存按钮；`#projects/<id>/profiles/<role>`、`/project` 展开并滚动到该行，Agent Profile 的「used by」链接到这里；Settings 编辑项目字段（名称、默认目录、描述、背景实时显示 `n / 10000`）和执行配置，一起保存，没有任务时可以删除项目。Tasks 页可以按项目筛选，选中项目时显示项目名和默认目录，并链接到项目页。Tasks 页默认隐藏定时任务创建的任务（勾选框「Hide tasks from schedules」，旁边显示隐藏了几个，取消勾选记在地址里 `scheduled=include`；从定时任务进入的列表不受影响）。新建项目的对话框也可以填背景。新建任务时先选项目或当场新建一个，项目有默认目录时工作目录可以不填。任务详情里可以把任务移到其他项目，任何状态都可以
- 项目接口：`GET/POST /api/projects` 列出（带任务数和进行中任务数）和新建项目，`PUT/DELETE /api/projects/<id>` 修改和删除，`GET/POST /api/projects/<id>/knowledge` 列出和新增项目知识、`PUT/DELETE /api/projects/<id>/knowledge/<doc_id>` 修改和删除（不返回正文），`GET /api/projects/<id>/installs` 列出本项目的安装和继承的全局安装，`POST /api/projects/<id>/skills` 新增项目 skill、`GET/PUT/DELETE /api/projects/<id>/skills/<skill_id>` 读取正文、修改和删除（重名返回 409），`background` 超过 10000 个字符、harness 超过 20000 个字符返回 400；Agent 默认值是 `GET/PUT /api/settings/agents` 和 `POST /api/settings/agents/reset-harness`；目录是 `GET /api/catalog`、`GET /api/catalog/<id>` 和 `POST /api/catalog/import`，安装是 `POST /api/installs` 和 `PUT/DELETE /api/installs/<id>`；`POST /api/tasks/create` 在已有项目或新项目里建任务；`PUT /api/tasks/<id>/project` 把任务移到另一个项目；`GET /api/tasks?project_id=<id>` 按项目列出任务

- Settings → Managers：创建、编辑、停用场景管家（职责提示词、Agent Profile、工具范围、任务可见范围、建任务方式），并为每个管家维护任务模板；默认管家只能改名称和描述
- **Work** 页（`#work`）始终作为一级导航「Work 工作台」展示在侧栏 Dashboard 之后，不再受 `tasks.conversations.enabled` 门控隐藏或重定向回 Dashboard；独立的 `#chat` 与 `#todo` 页已下线并重定向到 `#work/manager`（`#chat?target=planner-<task_id>` 重定向到 `#work/task/<task_id>`）。`tasks.conversations.enabled` 仅决定已开始任务的中间对话栏是否走 `task-chat:<task_id>`（关闭或未开启 `manager_answers` 时回退为该任务的 Planner 对话）。左列从上到下是唯一的主按钮 New task、打开快速切换的搜索、固定的 Manager（`#work/manager`，在工作台内直接与默认管家对话并并排展示 `WorkAttention` 待办栏），然后按「要不要我」分成四组：等你回复（未答关卡，含仍在执行或等你决定花费）、进行中、默认收成一行「等待中 · N」的等待中（N 是响应里 waiting 与 pending 的合计，覆盖全部页；当前选中的任务在这组时展开，选中行不会消失）、以及展开第一页的最近完成（可按项目和状态筛选，按游标 Load more）。「等你回复」的标题用响应里的 needs_you_total，这是同一筛选下全部页里需要回复的任务总数，文案写成「共 N」。这一组每一行在标题下显示关卡问题的第一行（服务端已截到 200 字）；没有这个问题的行不显示。定时任务不再列在这里，只留一条链到 Schedules 页：失败数用响应里的 failing_total，这是全部页里失败日程的总数，文案写成「失败共 N」。这一页已加载的日程里有正在跑的，再写「有任务在跑」。响应没给 needs_you_total 时，不把已加载条数写成总数。响应没给 failing_total 时，不把已加载日程的连续失败次数加起来当成总数；有失败的已加载日程写成「已加载失败 N」（N 是这些日程的个数），一个都没有则不写失败数字。项目名是每一行上的小标签，不再作为分组标题。每一行的标题独占首行，关卡问题在标题下面，第二行用小圆点和简短状态、项目名，等你回复只显示一次并带关卡数，另有未读点。未读点用这一行的 unseen：新消息、打开的关卡、完成或失败的步骤（含任务结束），进度上报不算。人停在这个任务页上时，只有新的活动到达才再次标成已读，5 秒内多条活动只标一次；页面隐藏或任务已结束时不再为此发请求。无标题任务在列表和中间标题都显示「未命名任务」及本地创建时间。点一行不刷新页面；选中任务时中间显示标题、状态、项目和 Open the task page，草稿阶段中间显示服务端需求正文和版本，输入的第一条消息成为需求，后续以空行追加；旁边复用开始控制，非空需求和有效目录齐全后才可开始，操作经服务端读回确认后才显示已确认。发送草稿不会启动 Planner，保存不确定时只重读，不重复写入。其他状态下面是与该任务现有 Planner 或任务管家的对话（只读最近的消息；能不能发送看对应目标的 can_send，不看任务分组）。Ctrl+K / Cmd+K 或搜索框打开快速切换，候选只来自服务端的 `tasks.select`。三栏（视口不窄于 1100px）时对话列至少 480px：拖动左栏或右栏会停在再拖就会窄于 480px 的位置；浏览器记住的栏宽按当前视口重新限制，放不下时先缩小右栏、再缩小左栏，窗口变宽后回到记住的宽度。页面不因此出现横向滚动。管家页的待办栏并排出现时，这 480px 只算对话，待办栏另留宽度。中间对话栏标题栏提供全屏按钮（管家对话与任务对话共用）：进入全屏后仅显示对话栏（标题、「现在」区块、消息流与输入框），隐藏全局侧栏、任务列表、右栏和待办栏；浏览器拒绝或不支持 Fullscreen API 时回退到全视口覆盖层；按 Esc（输入法组合期间不退出）或点击「退出全屏」返回原布局，保持各栏宽度、滚动位置与正在输入的草稿。浏览器原生全屏期间，Ctrl+K / Cmd+K 不打开快速切换，因为切换层在全屏元素之外，打开后看不见。
### Telegram

- Bot 长轮询接入
- 支持 `/start`、`/status`、`/new`、`/stop`、`/profile`、`/help` 命令（`attention.enabled` 打开时还有 `/todo`，原样交给管家）；`/new`（不带参数）开始新的 Manager 会话，`/stop`（不带参数）停止管家当前对这个聊天的回复；`/profile` 列出这个会话可选的 Agent Profile，`/profile <编号|名称|id>` 切换，`/profile 0` 改回跟随 Settings，由 Looper 自己回答
- 消息自动分段（4000 字符限制）
- Settings 配置项：
  - **Bot token**：BotFather 给的 token，存在与配置分开的 `channel_secrets` 表里，接口只返回是否已保存（`has_bot_token`），导出时不包含
  - `bot_token_env`：没有保存 token 时读取的环境变量名，默认 `LOOPER_TELEGRAM_BOT_TOKEN`
  - `allowed_user_ids`：发送者白名单，Telegram 的数字用户 ID（负数是群或频道，不是发送者）；以前存的逗号分隔字符串仍然能读。`LOOPX_TELEGRAM_ALLOWED_USERS` 不再生效
- 名单外的发送者发 `/start`、`/status`、`/new`、`/stop`、`/profile`、`/help` 也得不到回复

### Lark（lark-cli）

- 需要 `lark-cli` 在 PATH 上且已登录，收发消息都通过它；处理私聊（`p2p`），群聊（`group`）里只处理 @ 机器人的消息（按事件 `mentions` 里有没有机器人自己的 open_id 判断），其余群消息完全忽略：不加表情、不存储、不交给 Manager；群里的状态消息和回答回复触发它的那条消息（`lark-cli im +messages-reply`），在群里发起的任务结束时通知发回该群并 @ 发起人；群里不发任务的分解、进度、阶段报告、等待超时和并发调整，也不附任务和定时任务的配置，定时任务的修改和启用、运行确认只有一句（私聊和控制台照旧）
- 文本命令原样交给 Manager：`/profile` 作为文本消息就能用（群聊里要 @ 机器人），同 Telegram，由 Looper 自己回答，不经 Claude
- 已准入的文字和富文本 `post` 交给 Manager；富文本保留 lark-cli 渲染的标题、段落、链接和代码缩进，提及显示为 `@名字`，移除机器人自己的提及。内联图片、图片消息和文件消息显示为编号的 `[image N]` / `[file N: name]`，以机器人身份下载后作为附件交给 Manager；`lark_bot` 也先渲染为相同格式。下载需要应用权限 `im:message:readonly`，准入、路由、Manager 开关检查通过并加表情后才开始；每条最多 10 个，每个最多 30 秒、整条最多 60 秒，图片和文件各限 20 MB，按内容只收图片、文本、PDF、Office 文档。文件在 runtime root 的 `chat-attachments/<channel-id>/<message-id>/` 私有目录保留 7 天；未收下的附件统一回复一行，已告知的状态随附件交给 Manager。出站回答、进度和通知中的附件路径替换为 `[attachment]`，文件名含空格和 Unicode 也完整替换
- 其他类型回复「暂不支持这类飞书消息（<type>），请发文字、富文本、图片或文件。」（群里回复原消息，私聊直接发送），不加表情、不交给 Manager；静默路由不回复，Manager 关闭时只回复既有的关闭提示。机器人消息、交互卡片和空消息继续忽略
- Settings 配置项 `profile`：lark-cli 的 profile，决定用哪个应用（也就是哪个机器人），为空时用 lark-cli 当前的 profile；每次调用都带 `--profile`。旧的 `app_id_env`、`app_secret_env` 启动时删除，没有 `profile` 的配置补上空的 `profile`，Settings 里才有这一项
- Settings 配置项 `allowed_open_ids`：发送者白名单，飞书用户在这个应用下的 `open_id`（`ou_` 开头）；open_id 因应用而异，名单记下它是为哪个应用建的，换成别的应用的 profile 后不启动，直到重建名单
- 启动前用 `lark-cli whoami` 和机器人信息核对能否以机器人身份收发，不行就不启动，Settings → Channels 显示原因；能就显示「Bot: 名字（app_id，profile）」
- Settings → Channels 可按姓名或邮箱搜索并添加发送者（以 lark-cli 登录的用户身份查），名单旁显示姓名，并列出最近被拒的发送者，可一键允许
- 回复以 Markdown 富文本发送（`--markdown`）
- 另有独立的 `lark_bot` 渠道（Lark (bot token)）：复用相同的消息适配器，通过开放平台收发；`app_id` 与 `domain` 存在配置，app_secret 存在 `channel_secrets.bot_token`，通过长连接接收消息。设置页有对应卡片。

---

## 生命周期管理

### AgentSupervisor

- 统一管理所有 Agent 的启动/停止
- 健康检查循环（30s 间隔）
- 常驻 Agent（Manager、TaskRouter、WorkerPool）：不健康就重启，不放弃；每次连续重启的等待翻倍，从 1 秒到最多 5 分钟，连续 5 分钟没有崩溃就重新从 1 秒算；连续重启 3 次算作反复崩溃（`crash_looping`），总览页和 `POST /api/v1/system/status` 显示，Manager 收到 `crash_looping` 和恢复后的 `recovered` 事件
- 动态 Agent（Planner）：由 TaskRouter 管理生命周期，不参与自动重启

### MessageBus

- 基于 `asyncio.Queue` 的进程内消息总线
- JSONL 日志持久化 + crash recovery。重启时，发给 Manager、TaskRouter 和渠道的未送达消息会重放；发给 Planner、Worker 的会丢弃，因为它们是按任务创建的实例，任务在服务启动时已被停掉，重放会重跑这些任务的活。之后压缩日志
- Topic 订阅：默认只观察；WorkerPool 用认领式订阅（`consumes=True`）接收 `WORK_ITEM` 和 `VERIFY_REQUEST`，接收后即标记为已送达

---

## 启动方式

```bash
# 启动 Agent 系统（在源码目录下运行）
uv run looper serve

# 或 Python 调用
from looper.agents.serve import serve_agent
serve_agent(host="127.0.0.1", port=8767)
```

Telegram 和 Lark 不需要启动参数，见「接入渠道」。

---

## 并发模型

- **按项目限并发**：Planner、Worker、Reviewer 各有一个"每个项目同时运行多少个"的上限（默认 8、16、8），在 Settings → Roles 按角色设置，在项目设置里按项目覆盖，改了立即生效；没有全机上限
- **Task 级并发**：TaskRouter 按项目排队，同一项目内先到先跑，一个项目满了不耽误别的项目
- **Worker 级并发**：WorkerPool 按项目和角色计数，满了的运行等待；Planner 把就绪的步骤都派出去，由这些上限决定同时跑几个。没结束的 Task 还可以给自己的 Worker、Reviewer 各设一个上限，在项目上限之内生效，在任务页或通过管家修改；不设时与以前相同
- **Task 隔离**：每个 Task 有独立的 Planner、Plan、状态持久化目录和 Planner 的 Claude 会话
- **Worker 隔离**：每个 Worker 在独立子进程中运行 `claude --print`
- **并行步骤的工作目录**：默认共用任务目录。项目设置 `step_workspaces` 为 `worktree` 时，任务目录是 git 检出、在分支上，和别的步骤同时跑的步骤各在自己的 git worktree 和分支上做；步骤被接受时，代码把它合并进任务目录的分支（每步一个合并提交），再派出依赖它的步骤，合不进去就交给 Planner 决定。被忽略的本地状态（`.venv`、`.env` 等）按项目设置 `workspace_links` 以符号链接指回任务目录（任务自己的 worktree 同样链接回工作区），链接从不进入步骤的结果；检出超过 1 GiB 时一次只派一个步骤。任务页的 Steps 列表和 Pipeline 卡片标出每个步骤的 worktree 状态，Overview 的 Step worktrees 一节列出任务开始时的分支和提交、每个 worktree（合不进去的类型和文件）、撤销命令，任务不在运行时可以丢弃还留着的 worktree。设计见[并行步骤的工作目录隔离 RFC](architecture/rfcs/step-workdir-isolation-v0.zh-CN.md)，实现见 [Agent 系统架构](architecture/agent-system.md#step-workspaces)

---

## 目录结构

```
looper/agents/
├── bus.py           # MessageBus + JSONL Journal
├── message.py       # MessageEnvelope 协议 + 地址常量
├── supervisor.py    # AgentSupervisor 生命周期管理
├── serve.py         # 启动入口
├── claude_cli.py    # ResidentClaude（常驻 Claude 进程）+ Claude 运行记录
├── channels/
│   ├── registry.py  # Channel 注册表
│   ├── web.py       # Web HTTP+SSE 适配器
│   ├── telegram.py  # Telegram Bot 适配器
│   └── lark.py      # 飞书适配器
└── tiers/
    ├── manager.py   # Manager Agent（管家）
    ├── task.py       # Task 实体 + TaskRouter
    ├── planner.py   # Planner Agent（编排器，per-task，常驻 Claude Code）
    ├── planner_protocol.py  # Planner 回复契约：类型和校验
    └── worker.py    # WorkerPool + WorkerProcess
```

---

## 界面设计（`web/`）

`web/` 是 agent 系统的 dashboard（React 19、Vite、Tailwind 4）。改动或复现任何界面之前先读这一节。有维护者认可的设计稿或截图时以它为准，本节只补充它没有规定的细节。

### 设计令牌与组件

- 颜色、字体和圆角只用 `web/src/index.css` 里 `@theme` 定义的令牌：默认柔和暖深色（并支持浅色纸张模式与跟随系统切换），外框与侧栏统一铺在 `--surface-shell` 柔和哑光底上，桌面端主工作区以圆角浮层卡片呈现，边框使用低对比度半透明细线，`--color-primary` 是低饱和靛蓝强调色，字体是 Inter 和 JetBrains Mono。组件里不写一次性的颜色、圆角或间距。
- 先复用 `web/src/components/ui/` 里的基础组件（Badge、Button、Card、Input、Switch），不为某一个页面另起一套视觉语言。
- 颜色用来表示状态，外加一处主要强调，不用来铺满大块区域。结构靠留白、网格和细边框。不用玻璃拟态、霓虹光晕、重阴影或大面积模糊。

### 赢得注意力

视口里每个可见元素至少要提供下面一样：

1. 改变用户理解或决定的**高价值信息**；
2. 用户此刻需要的**必要交互**；
3. 值得一看的**呈现**：清楚的构图、有用的对比，或帮助理解的动效。

这是"或"的关系，不要求每个元素三样都有，也不是追求极简。装饰性的堆砌、原始协议字段、重复的状态、给每项能力都配一个按钮，都不会因为摆在那里就值得注意。要按整个视口判断，包括多个组件重复展示的信息。

- 动手前先列出可见元素和各自的价值。对话、结果和待决定的事要放在显眼处，常规活动合并展示。相关的控制和细节一步可达，不要连跳几页。
- 不要把失败、缺少的权限、不确定的观察或需要判断的操作折叠成一句让人放心的成功摘要。界面只挑选事实，不从文字或计数推断出"已执行""已通过"或"已完成"。

### 状态与隐私

- 颜色只是辅助信号，状态一定同时有文字或图标。
- 界面不显示凭据或密钥。PR 里的截图去掉本机路径和私有数据。

### 动效、可访问性与响应式

- 动效只用来解释状态变化，不装饰静止的内容。控件过渡 120–200ms，区块过渡 200–350ms，优先用透明度和小幅位移，并遵守 `prefers-reduced-motion`。不要让大块区域持续闪动。
- 对比度达到 WCAG AA。用语义化 HTML，键盘焦点要看得见。支持键盘导航、缩放和窄视口，中英文布局同样可读。
- 窄屏单列，宽屏再分栏。图表和代码不要缩到看不清，改为重新排版，或在限定区域内横向滚动。
- 布局（分栏、换行、显示什么）按宽度断点；触控尺寸按输入方式：`pointer-coarse:` 下交互目标不小于 44 px、表单文字 16 px（iOS 聚焦时不放大），用鼠标的桌面保持原样。全高布局用 `dvh`，不用 `vh`。

### 改界面的流程

1. 先读本节，再看真实页面、源码或设计稿，列出行为、状态、断点和文案。
2. 没有规定的视觉细节，对应到上面的令牌和组件。
3. 在真实浏览器里检查（无头 Chrome 即可，见开发计划第 1 节）：
   - 桌面宽度（如 1280 px）、平板（如 768 px）和手机（如 390 px 竖屏、844 × 390 横屏）；
   - 有数据、为空、出错和不可用几种状态。
4. 迁移框架或复现已有界面时，外观和行为都必须保持一致。
5. PR 里附截图：前后对比，说明哪些元素值得注意、哪些被合并，以及键盘操作和返回原处是否正常。

### 检查清单

- [ ] 读过并遵守本节。
- [ ] 复用了 `@theme` 令牌和 `components/ui` 组件，没有重复定义。
- [ ] 在浏览器里看过桌面、平板和手机宽度。
- [ ] 键盘、焦点、对比度和减少动效的行为都保留。
- [ ] 中英文内容都可用。
- [ ] 首屏或高保真的改动附了截图。
- [ ] 界面和截图里没有私有数据或本机路径。

---

## 桌面交互与编排演进规划（对标 Orca 源码级差距）

Looper 已具备三层强约束质量闭环（`Manager → Planner → Worker + 强制独立 Reviewer`）、PostgreSQL 持久化账本、`AgentRoom` 代码级防游说边界、Cost Guard、全局消息路由、原生 SwiftUI iOS 客户端与零配置可选 Docker Relay、Managed Browser（Mode A）与无打扰后台桌面服务（Mode C）。通过对标桌面级 Agent 工作站（Orca）的源码级对照，已将 8 大真实差距与 P0–P2 分期补齐路线（含明确不照搬的反模式边界）沉淀至 [desktop-ux-and-agent-ergonomics-v0.zh-CN.md](architecture/rfcs/desktop-ux-and-agent-ergonomics-v0.zh-CN.md)：

1. **Phase E1（P0-1）多账号凭证池、实时额度监控与限流自动切换**：为 `agy`（基于 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` 文件级物理隔离与 `1.5.30` unified 槽位，根治老进程覆写新号并修复 `agy_usage.py`）、`claude_code`（`CLAUDE_CONFIG_DIR`）与 `codex`（`CODEX_HOME`）构建独立账号池、后台额度采集与防惊群 429 自动轮转。
2. **Phase E2（P0-2 / P0-3）Webhook/工单事件驱动 + Web 工作台白盒评审升级**：复用 `looper/relay/` 落地带 `where/pick/subjectFrom` 主体折叠的通用 Webhook、定时任务无 LLM Precheck 与 Issue Tracker 闭环；在 `web/` 补齐 `WorkChanges` 轻量内联 Diff + 行内 Review Note 回传对话、全局 `Cmd/Ctrl+K` PG 全文检索、全局单点 Attention 胶囊与划词引用。
3. **Phase E3（P1-1）单机引擎韧性与续做原语**：Worker 返工三级上下文复用（`steer → resume_session → fresh`）+ Turn-Only Interrupt、`unverifiable ≠ exited` 三段围栏止损、Awake-Only Clock 防合盖误超时与 `keeper` 原子发布/子进程风暴熔断。
4. **Phase E4–E5（P1–P2）全端验证跃升与弹性联邦**：Mode A `ActionEffects` + 增量快照与受控 Cookie 导入、Mode C 后台无打扰事件投递与树 Diff、轻量 iOS Simulator 验收驱动、iOS 链路滞回防抖，以及弹性环境 `EnvironmentProviderDriver` 与轻量化远端执行节点 `looper-node`。
