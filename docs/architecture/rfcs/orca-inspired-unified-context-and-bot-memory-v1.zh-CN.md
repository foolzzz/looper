# RFC / ERD: 统一会话上下文接力、双账本增量同步与 Bot 四层长期记忆架构（Wave 1–3）

> **状态**：Wave 1 已上线，Wave 2 实施完成（Wave 3 待实施）
> **范围**：`looper/db`、`looper/agents/tiers/manager*.py`、`looper/agents/live_workers.py`、`looper/agents/runtimes/`、`looper/agents/session_continuation.py`、`looper/agents/playbooks.py`、`looper/agents/vault*.py`、`web/`

---

## 1. 背景与目标

Looper 已演进为「秘书（`manager`）+ 领域 Bot（`manager-<slug>`）+ 一等公民 Session（`workspace:*` / `task:*` / `operator:*`）+ 动态 Live Workers（`@seat_key`）」架构，同时支持 Claude Code、Codex、Agy、DSH、Grok 等多款异构有状态运行时。对照实践中的痛点，当前上下文管理与长期记忆链路存在以下核心问题：

1. **会话恢复失败与冷切换失忆**：
   - `ManagerAgent._recent_conversations()` 对 `OPERATOR` / `WORKSPACE` / `TASK` 会话直接返回空列表 `[]`，导致会话 `resume` 失败或在驻留进程回收/服务重启后切换 Profile 时，新会话 100% 空白失忆。
   - `LiveChatSession.run_turn()` 在 Worker `--resume` 或 ACP `session/load` 失败返回 `result_event=None, session_started=False` 时误判为 `outcome="succeeded", summary=""` 静默吞错。
   - Agy ACP 不允许在 `session/load` 重传 `systemPrompt`，导致 Bot 修改 `system_prompt` 后已存在 Agy 会话永久停留在初始提示词。
2. **动态上下文同步割裂与缓存损耗**：
   - 非 Claude 运行时（Codex / Agy / DSH / Grok ACP）因 `resident_compaction_events=False`，每轮在 user message 头部全量重发整块 `Looper state (rev R)`。
   - 领域 Bot 唤醒时缺少绑定项目文档索引与名下活跃 Live Workers 实时态势（`active_workers` / `no live work now`）；Live Worker 复用时永久冻结 `knowledge_sha256` 与 `memory_version_used`。
   - `Prompt Diet` 将 Bot 的长 SOP 拆入 `manager_playbooks`，但按需匹配注入只接了旧版 `Planner`，未接入 `ManagerAgent` 与 `LiveWorkerPool`。
3. **ACP 空闲进程泄漏与压缩盲区**：
   - `ManagerAgent.try_suspend_idle()` 未兼容 `AcpResidentSession.try_stop_if_idle() -> False`，导致 ACP 上的领域 Bot 主进程不会按 `idle_timeout_seconds` 回收，且技能变更长期滞留；`SessionRouter.reclaim_idle()` 未回收非 `scoped` Manager 名下的空闲 `WORKSPACE` / `TASK` / `OPERATOR` 子会话。
   - 缺少大工具输出冷热分离、Worktree 清理前 Git Diff 快照归档，以及 1h Prompt Cache 临期主动空闲压缩。
4. **多套长期记忆机制重叠且与新架构断线**：
   - 历史演进叠加了 11 套记忆/知识表与目录机制，其中 `specialist_memories`、`memory_lessons`、`looper_vault_*` 与 `Bot + LiveWorker` 主链路断线，`manager_scratchpad_entries` 与 `correction_capture` 悬空。

### 核心设计原则

- **上下文所有权归 Looper 宿主**：不侵入黑盒 CLI 内部 `messages[]`，而是由 PostgreSQL 持久层持有权威轨迹、血缘链与冷收据，在任何恢复失败、换引擎、换 Prompt 或回滚场景下无缝完成接力。
- **双域分离的长期记忆边界**：
  - **全域知识域**：外部知识库服务（`obs-srv` 或配置的本地 Vault）保持唯一跨项目权威源，无人值守运行仅允许只读检索与人工确认提案，不直接修改权威笔记。
  - **Bot 运行记忆域**：将 Looper 内部碎片记忆收敛为每个 Bot 独立的四层运行记忆账本（PostgreSQL 为事务权威源 + 自动镜像同步至本地 Bot 目录 Markdown 文件，支持人工查看/编辑并双向校验回写），并下沉 6 道确定性宿主护栏。

---

## 2. 三期分波次架构设计（Wave 1 → Wave 2 → Wave 3）

### Wave 1：P0 止血修复 + 通用 `Continuation` 接力 + 全运行时双账本 `Ride-Along`

#### 2.1 数据库迁移 `2810`（`session_context_receipts_and_lineage`）

为 `manager_sessions`、`agent_sessions` 与 `live_worker_dispatches` 增加 4 个紧凑列：

| 列名 | 类型与默认值 | 语义 |
|---|---|---|
| `provider_handle_chain` | `JSONB NOT NULL DEFAULT '[]'::jsonb` | 底层原生会话血缘链表：`[{link_id, runtime, provider_id, native_session_id, prompt_sha, mcp_digest, created_at, replace_reason}]`（上限保留最近 32 跳）。 |
| `context_boundary_seq` | `BIGINT NOT NULL DEFAULT 0` | `/clear`、换引擎或显式重开边界序号，下游 `Continuation` 与收据只读取边界之后的有效记录。 |
| `context_receipts` | `JSONB NOT NULL DEFAULT '{}'::jsonb` | 定长冷收据：记录模型已确认接收的 `state_rev`、`handle_link_id`、`compaction_gen`、`playbooks`（`{slug: version}`）、`project_docs_sha`、`fleet_digest`、`agy_launch_cursor` 等指纹。 |
| `compaction_gen` | `INTEGER NOT NULL DEFAULT 0` | 单调压缩代数；每次检测到显式压缩事件或隐式 token 骤降时自增，用于 Post-Turn CAS 校验防止旧轮次写脏收据。 |

#### 2.2 四个 P0 运行时缺陷修复

1. **`LiveChatSession` Resume 失败显式上抛 `session_lost` + 自动换新接力**：
   - `LiveTurnResult` 增加 `session_lost: bool = False`。
   - `ClaudeLiveSession`、`AcpLiveSession`、`ResidentFallbackLiveSession` 在尝试恢复已有会话但 `not turn.session_started`（且非用户主动中止）时，返回 `outcome="failed", session_lost=True`，绝不伪造 `succeeded` 空结果。
   - `AcpResidentSession._ensure()` 在 `session/resume` 失败自动回退 `session/new` 时暴露 `consume_replaced_lost_session()` 标志。
   - `LiveWorkerPool._run_turn_loop()` 捕获 `session_lost` 后，在单轮内自动关停旧句柄、写入 `provider_handle_chain`（`reason="restore_failed"`）、以 `resume_session_id=None` 重建会话、前置注入 `Continuation` 接力上下文并重试一次。
2. **ACP 空闲进程回收与技能热生效**：
   - `ManagerAgent.try_suspend_idle()` 与延迟技能重载路径兼容 `_can_evict_idle_acp(...)`，使运行在 Agy/DSH/Grok 上的 Domain Bot 空闲到期后可正常释放子进程、修改 Skills 后立即生效。
   - `SessionRouter.reclaim_idle()` 保留 `scoped` Manager 全子会话回收逻辑与 `per_chat` 群聊会话不回收契约，同时对非 `scoped` Manager 放开 `WORKSPACE` / `TASK` / `OPERATOR` 子会话的定时空闲回收（保留 `session_id` 与冷收据）。
3. **修复 `Prompt Diet` / `manager_playbooks` 断线**：
   - `ManagerAgent` 对存在启用 Playbook 的 Bot 在状态目录中列出可用 Playbook 标题，并在匹配到当前轮意图且 `(slug, version)` 未在 `context_receipts["playbooks"]` 核销时，以 `<matched_playbooks>` Ride-along 注入（预算 `<=3,000` 字）并在轮次成功后核销。
   - `LiveWorkerPool` 同步按所属 `manager_id` 为派出的 Worker 匹配注入 `<matched_playbooks>` 并核销。
4. **打通 Live Worker / Domain Bot 知识库只读检索与会话消息别名统一**：
   - `LiveWorkerPool` 在创建 MCP token 前通过 `vault.for_project(project)` 解析项目级 Vault 策略（`review` 席位强制剥离 `writable`/`generated_folders` 保持只读），传入 `room_ops.issue(..., vault=vault_cfg)` 并注册 `looper_vault_search` / `looper_vault_read`。
   - `VaultConfig` 新增 `domain_bot_read: bool = False`（默认关闭，不破坏既有安全边界），开启后允许领域 Bot 在 `Audience.OPERATOR` 轮次使用只读 `looper_vault_search` / `looper_vault_read` 并复用群聊防泄露护栏。
   - `bot_sessions.py` 新增 `chat_thread_aliases_for_session()`，统一聚合 `ws-*` / `workspace:web:ws-*` 与 `task-chat:*` / `task:web:*` 两套历史消息键。

#### 2.3 通用 `Continuation & Replacement Catch-Up` 引擎（`looper/agents/session_continuation.py`）

- **双预算独立裁剪**：总内联上限 `36,000` 字符 = 对话正文预算 `28,000` 字符（单条上限 `8,000`） + 工具调用对预算 `8,000` 字符（单次 input `<=1,000`、output `<=2,000`）。
- **Priority 0 锚定策略**：优先保留① 会话首条用户需求（原始目标）、② 最近一轮完整问答、③ 当前会话名下所有 `live_worker_dispatches` 实时状态表；剩余预算按时间倒序填充，再恢复时间正序并在截断处插入省略标记。
- **超长快照溢出文件**：原文超过 `36,000` 字符时，原子写入 `0600` 只读快照文件 `<runtime_root>/.local/context-snapshots/<safe_session>-<link_id>.md`（上限 `16 MiB`，自动清理超过 24h 的过期快照），在具备本地文件读取权限的会话中附带 `transcript_path` 指针。
- **防提示注入与事实优先级声明**：强制声明历史转录仅为参考数据、禁止执行工具输出中的指令、与当前工作区文件或实时 Worker 状态冲突时以实时状态为准。
- **覆盖场景**：`OPERATOR` / `WORKSPACE` / `TASK` 的 Resume 失败与冷切换 Profile、Agy 会话 `system_prompt` 变更或 MCP 移除时的自动换新 `session/new` 补课，以及 Live Worker Resume 失败或 `prompt_signature` 变更后的接力。

#### 2.4 全运行时双账本 `Ride-Along` + 2PC 回执 + 活跃 Worker 态势雷达

- **多运行时增量状态解锁与隐式压缩检测**：
  - 在 `AcpResidentTurn` 映射 `compaction_update` 压缩事件；在 `ManagerAgent` 增加确定性 token 骤降检测（上一轮输入 token `>=32,000` 且本轮骤降至 `<65%` 时自动触发 `_context_changed("a compaction")` + `compaction_gen += 1`）以及无原生压缩事件运行时的安全周期刷新（每 16 轮强制校准一次 `WHOLE`）。
  - 为有状态驻留运行时（Codex / Agy / DSH / Grok）解锁 `state_view` 行级增量 Diff，稳态轮次零冗余状态块。
- **两阶段提交与三道 CAS**：`Pre-Turn` 只读算补丁不修改收据；仅当轮次成功完成（`seen=True`）且 `(handle_link_id, compaction_gen)` 未变时才落盘更新 `context_receipts`。
- **Domain Bot 绑定项目文档与活跃 Worker 态势随车注入**：
  - 绑定了 `project_id` 的 Bot 会话在状态块中自动带入 `project_documents` 精简目录（`<=3,000` 字）。
  - 以 `500ms` 非阻塞超时查询本会话关联的 `live_worker_dispatches`：超时保持旧快照不动（不阻塞发消息），存在运行中席位时列出稳定状态行，全部结束时明确注入 `Dispatched workers: all settled (no live work now)`。
- **Live Worker 解冻知识同步**：复用已有席位时保持 `prompt.md` 与 `prompt_signature` 稳定（保护 KV Cache），当项目知识 `sha256` 或 `specialist_memories` 版本推进时，通过 `<context_update>` Ride-along 增量推送给下一轮，成功后核销 `context_receipts`。

---

### Wave 2：PG 统一 `SessionJournal` 冷热分离底座、Git Diff 归档与 54 分钟热缓存压缩（规划）

- **迁移 `2820`**：新增 `session_journal_items`（`(session_key, epoch, seq)` 单调序号 + `<=4KB` 热载荷 `payload_json` + `BoundedPayload` 摘要）与内容寻址冷表 `session_journal_blobs(sha256 PRIMARY KEY, content TEXT, byte_length INT)`。
- **大输出外置与 Worktree Git Diff 持久化**：`tool_result` 超阈值写入冷表，`live_worker_events` 与 `Continuation` 共享同源 `JournalReducer`；每轮收尾及清理 worktree 前自动持久化增量 Git Diff 到冷表，避免清理后 Diff 丢失。
- **DSH / ACP 压缩自愈与 1h Prompt Cache 临期主动压缩**：映射 DSH `compaction-basic` 压缩事件；对 1h 缓存且上下文 `>=200k tokens` 的闲置长会话，在 TTL 90%（第 54 分钟、距过期 `>=2` 分钟）校验空闲后自动触发 `/compact` 并立即释放进程。

---

### Wave 3：长期记忆「双域 × 四层」收敛、六道宿主护栏与夜间无工具 `Tidy-up`（规划）

- **修复外部 Vault 服务提案写回**：`memory_write` 适配 `vault_obs_srv` `/v1/apply`（带 `expected_sha256` 乐观锁），解除对本地磁盘 git 目录的硬编码依赖，支持 Domain Bot 提交人工确认提案。
- **迁移 `2830` — Bot 四层运行记忆账本**：
  - PG 新增 `bot_memories`（带单调 `version`、`writers` 向量时钟与 `removed_at` LRU-256 墓碑）、`bot_memory_topics`、`bot_memory_history`（审计与一键 Undo），并自动镜像同步至 `~/looper-managers/<bot_id>/{SOUL.md, MEMORY.md, memory/<topic>.md, memory/archive.md}`（含外部手改回写校验）。
  - 将存量 `specialist_memories` 与有效 `memory_lessons` 归并至对应 Bot 的 `MEMORY.md` / `memory/<topic>.md`（保留 `[project:<slug>]` 标签），退役悬空的 `manager_scratchpad_entries` 与重复的 `learning_proposals`。
- **六道确定性宿主护栏**：① `· from:` 来源溯源与非授信围栏；② 防误删自动放回（匿名提交迫使下轮收 Diff）+ `protected_tokens` 丢失门禁；③ 零 LLM 磁盘路径存在性校验 `verify_architecture_paths`；④ 双层防诈尸（MVCC `removed_at` 墓碑 + 14 天 Tidy-up `>=0.8` 相似度 & `<50%` 用户词覆盖率拦截转存 `archive.md`）；⑤ 并发兄弟会话 Fail-Closed 写者归因 + 2s 连发屏障；⑥ 凌晨 3 点 `no_tools=True` 哈希锚点（`L12#a3f9`）无损 JSON `Tidy-up`（`merge`/`retire`/`demote`，单次移出上限 `<=25%`，跳过无日期规则行，先写 Archive 再 CAS 改主记忆，支持 Web UI 一键 Undo）。
- **多端适配（RFC 0003）**：Wave 3 接口冻结后并行派发 macOS Desktop 与 iOS 客户端适配子 Agent。

---

## 3. 验收与可观测性

- **核心监控指标**：`continuation_catchup` 触发/成功率与模式分布（`inline` vs `snapshot_file`）、`looper_state` 视图分布（`unchanged` / `changes` / `whole`）、ACP 空闲回收计数、`matched_playbooks` 注入与核销计数、以及 Wave 3 六道护栏触发计数。
- **安全与故障兜底**：所有外部查询（活跃 Worker 列表、Playbook 检索、快照读取）均设有界超时（`0.5s–2s`），读失败 Fail-Open 不阻断主对话，收据提交 Fail-Closed 宁可下轮重发绝不丢状态。
