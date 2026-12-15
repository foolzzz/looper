# Phase E2: Event-Driven Webhook Gateway 与全局待办胶囊（v0）

## 1. 背景与目标

Looper 当前支持聊天渠道、定时任务（Schedules）和 API Client 触发任务，但尚缺少面向外部事件流（如 GitHub PR/Issue、告警平台、CI/CD 通知）的标准化入站 Webhook 网关；同时用户在切换不同页面时，缺少一个常驻侧边栏的轻量待办提示入口来感知待处理的 `attention` 项。

本阶段（Phase E2）落地两部分能力：

1. **事件驱动 Webhook Gateway（`webhooks_gateway`）**：
   - 提供预鉴权（Pre-Operator-Auth）HTTP 入口 `POST /api/webhooks/<webhook_id>`，通过恒定时间 HMAC-SHA256 验签保护。
   - 支持声明式规则引擎：`where_rules`（事件过滤）、`pick_paths`（安全字段裁剪，16 KiB 上限）与 `subject_from`（主题归一化键与事件折叠，避免同一 PR/告警风暴刷屏建新任务或开新会话）。
   - 所有外部 payload 在进入 Manager 会话或 Task 需求/补充说明前，必须经过不可信内容围栏（Untrusted Content Fence）。
   - 提供 Operator-only `/api/v1/webhooks/*` 管理 API（7 个操作），并受移动端只读设备策略保护。
2. **侧边栏全局待办胶囊（Global Attention Pill）**：
   - 挂载于侧边栏 `<nav>` 外部（不影响既有主导航顺序与测试契约），轮询 `/api/v1/attention/summary` 汇总数量。
   - 待办数为 `0` 或功能关闭时不渲染；`> 0` 时展示紧凑柔色胶囊，点击直接跳转 `#work` 工作台。

---

## 2. 数据库结构（Migration `2680`：`webhooks_gateway`）

新增迁移模块 `looper/db/migrations/webhooks_gateway.py`（`name = "webhooks_gateway"`, `order = pending_order = 2680`），包含两张表：

### 2.1 `webhooks` 表

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `webhook_id` | `TEXT` | `PRIMARY KEY` | 严格匹配 `^[a-z0-9][a-z0-9_-]{0,63}$` |
| `name` | `TEXT` | `NOT NULL` | 展示名称 |
| `enabled` | `BOOLEAN` | `NOT NULL DEFAULT true` | 启用开关 |
| `secret_hint` | `TEXT` | `NOT NULL DEFAULT ''` | 掩码提示（明文密钥绝不入库） |
| `signature_header` | `TEXT` | `NOT NULL DEFAULT 'X-Hub-Signature-256'` | 签名请求头名 |
| `where_rules` | `JSONB` | `NOT NULL DEFAULT '[]'::jsonb` | 最多 8 条声明式过滤规则 |
| `pick_paths` | `JSONB` | `NOT NULL DEFAULT '[]'::jsonb` | 最多 24 条点路径字段裁剪清单 |
| `subject_from` | `JSONB` | `NOT NULL DEFAULT '[]'::jsonb` | 用于计算主题折叠键的点路径列表 |
| `target_kind` | `TEXT` | `NOT NULL CHECK (target_kind IN ('manager', 'task'))` | 投递目标类型 |
| `target_manager_id` | `TEXT` | `NOT NULL DEFAULT 'manager'` | 目标 Manager ID |
| `target_project_id` | `TEXT` | `NULL` | 目标 Project ID（`target_kind='task'` 时必填） |
| `prompt_template` | `TEXT` | `NOT NULL DEFAULT ''` | 可选前置处理指令模板 |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT now()` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT now()` | 更新时间 |

### 2.2 `webhook_deliveries` 表

| 字段 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `delivery_id` | `TEXT` | `PRIMARY KEY` | 投递唯一 ID（`whd_<hex>`） |
| `webhook_id` | `TEXT` | `NOT NULL REFERENCES webhooks(webhook_id) ON DELETE CASCADE` | 关联 Webhook |
| `external_event_id` | `TEXT` | `NOT NULL DEFAULT ''` | 外部去重 ID（`X-GitHub-Delivery` / `X-Webhook-Id`） |
| `subject_key` | `TEXT` | `NOT NULL DEFAULT ''` | 归一化主题键（最长 200 字符） |
| `status` | `TEXT` | `NOT NULL CHECK (status IN ('accepted', 'folded', 'filtered', 'duplicate', 'failed'))` | 投递结果状态 |
| `target_ref` | `TEXT` | `NOT NULL DEFAULT ''` | 投递落点（`session:<id>` 或 `task:<id>`） |
| `picked_payload` | `JSONB` | `NOT NULL DEFAULT '{}'::jsonb` | 裁剪后的负载快照（上限 16 KiB） |
| `error` | `TEXT` | `NOT NULL DEFAULT ''` | 失败时的错误摘要 |
| `received_at` | `TIMESTAMPTZ` | `NOT NULL DEFAULT now()` | 接收时间 |

索引：
- `idx_webhook_deliveries_webhook_time ON webhook_deliveries (webhook_id, received_at DESC)`
- `idx_webhook_deliveries_subject ON webhook_deliveries (webhook_id, subject_key, received_at DESC)`
- `idx_webhook_deliveries_external_event ON webhook_deliveries (webhook_id, external_event_id)`

回滚 DDL：按外键依赖顺序 `DROP TABLE IF EXISTS webhook_deliveries; DROP TABLE IF EXISTS webhooks;`。

---

## 3. 安全边界、密钥存储与 HMAC 鉴权

1. **严格路由隔离**：
   - `operator_auth.Access.WEBHOOK` 仅匹配 `/api/webhooks/` 前缀；
   - `http_server.py` 仅放行 `POST /api/webhooks/<webhook_id>`，其他 HTTP 方法返回 `405 Method Not Allowed`，非法 ID 或多段路径直接返回 `404 Not Found`；
   - 请求体大小上限 `256 KiB`（`WEBHOOK_BODY_MAX_BYTES = 256 * 1024`），在读取请求体前即以 `413 Content Too Large` 拒绝。
2. **本地文件隔离密钥**：
   - 签名密钥仅存于 `<runtime_root>/.local/webhooks/<webhook_id>.secret`；
   - 目录权限 `0700`，密钥文件权限 `0600`，写入通过 `O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW` 临时文件 + `fsync` + 原子 `os.replace` 完成，读取通过 `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` + `fstat` 校验普通文件、属主与 `0600` 权限；
   - `webhook_id` 严格受 `^[a-z0-9][a-z0-9_-]{0,63}$` 约束，杜绝路径穿越；
   - 明文密钥仅在 `webhooks.create` 与 `webhooks.rotate_secret` 响应中一次性返回，绝不写入 PostgreSQL 或日志。
3. **恒定时间 HMAC-SHA256 验签**：
   - `verify_signature(secret, raw_body, header_value)` 接受 `sha256=<64-hex>` 或 `<64-hex>` 格式，使用 `hmac.compare_digest` 恒定时间比对；
   - 验签失败返回 `401 Unauthorized`，禁用状态返回 `403 Forbidden`。
4. **不可信内容围栏**：
   - 所有转发给 Manager 或 Task 的负载均封装在：
     ```text
     [UNTRUSTED WEBHOOK CONTENT webhook=<id> delivery=<did> at=<iso>]
     ...
     [/UNTRUSTED WEBHOOK CONTENT]
     ```
   - 序列化内容中的闭合标记会被转义中和，防止外部 payload 逃逸围栏；向已有任务追加补充说明时显式标记 `from_operator=False`。

---

## 4. 声明式规则引擎与主题折叠

### 4.1 安全点路径遍历

点路径仅允许由 `.` 分隔的非空段组成（最长 256 字符、最多 16 段），拒绝任何以 `_` 开头的段以及 `{"__proto__", "constructor", "prototype"}`。支持嵌套字典键和数组非负整数下标访问。

### 4.2 `where_rules` 过滤

- 最多 8 条规则，全部满足（逻辑 AND）才放行；规则列表为空时默认放行。
- 支持操作符：`eq`、`neq`、`in`、`contains`、`prefix`、`exists`。
- 未通过过滤的请求记录 `status='filtered'`，返回 HTTP `202 Accepted` 且不触发任何 Agent 动作。

### 4.3 `pick_paths` 裁剪

- 最多 24 条点路径；按声明路径提取字典视图，序列化 JSON 强制限制在 `16 KiB` 以内（超限时截断超长字段或尾部键并附加 `_truncated: true`）。

### 4.4 `subject_from` 折叠与去重

1. **外部事件去重**：读取 `X-GitHub-Delivery` 或 `X-Webhook-Id` 作为 `external_event_id`，同 Webhook 命中历史投递时记录 `status='duplicate'` 并直接返回原 `target_ref`，不重复触发。
2. **主题键计算**：根据 `subject_from` 提取非空标量字段并归一化拼接，上限 200 字符（超长时保留前缀 + 12 位 SHA-256 摘要保唯一性）。
3. **主题折叠**：
   - 若同 `(webhook_id, subject_key)` 的最近有效投递（`status IN ('accepted', 'folded')`）指向一个仍处于非终态（非 `completed`/`failed`/`cancelled`/`stopped`）的任务 `task:<id>`，则向该任务追加持久补充说明（`task_journal` `supplement`），若该任务已有活跃 Planner 则同时唤醒，记 `status='folded'`；
   - 若 `target_kind == 'manager'`，按 `webhook:<webhook_id>:<sha256(subject_key)[:16]>` 生成稳定会话线程 ID，若已有该线程投递则折叠进同一会话线程并记 `status='folded'`，否则新建会话投递并记 `status='accepted'`；
   - 若 `target_kind == 'task'` 且无活跃可折叠任务，则在 `target_project_id` 中创建新任务并记 `status='accepted'`。

---

## 5. HTTP 入口与 Operator v1 API 契约

### 5.1 入站 Webhook 端点

- `POST /api/webhooks/<webhook_id>`（无需 operator token，使用 HMAC 签名校验）
- 响应体结构：`{"status": "accepted|folded|filtered|duplicate|failed", "delivery_id": "...", "subject_key": "...", "target_ref": "..."}`

### 5.2 Operator v1 管理接口（`looper/agents/v1_domains/webhooks.py`）

全部 `operator_only=True`、`level=ActionLevel.INSIDE`，并在 `tests/operation_levels.json` 注册：

| Operation ID | Path | Risk | Read-only Mobile |
| --- | --- | --- | --- |
| `webhooks.list` | `/api/v1/webhooks/list` | `read` | 允许 |
| `webhooks.create` | `/api/v1/webhooks/create` | `write` | 拒绝 |
| `webhooks.update` | `/api/v1/webhooks/update` | `write` | 拒绝 |
| `webhooks.delete` | `/api/v1/webhooks/delete` | `high` | 拒绝 |
| `webhooks.rotate_secret` | `/api/v1/webhooks/rotate_secret` | `write` | 拒绝 |
| `webhooks.deliveries_list` | `/api/v1/webhooks/deliveries_list` | `read` | 允许 |
| `webhooks.test_fire` | `/api/v1/webhooks/test_fire` | `write` | 拒绝 |

---

## 6. 前端界面设计

1. **Settings -> Webhooks（`web/src/components/webhooks-settings.tsx`）**：
   - 注册于 `SETTINGS_PAGES`（位于 `routing` 之后）并在 `web/src/pages/settings.tsx` 挂载；
   - 中文工作台标签：新建/编辑 Webhook（名称、目标类型 `manager`/`task`、目标 Manager / Project、`where_rules`、`pick_paths`、`subject_from`、`prompt_template`、启用状态）；
   - 创建或轮换签名密钥后一次性展示明文密钥与「复制」按钮，并提供入站 URL 展示与一键「测试触发」及近期投递记录查看。
2. **Global Attention Pill（`web/src/components/global-attention-pill.tsx`）**：
   - 挂载在 `web/src/components/sidebar.tsx` 的 `<nav>` 外部（位于命令面板按钮与 `<nav>` 之间，保持 `nav[0]` 按钮顺序不变）；
   - 通过 `fetchAttention()` 获取待办总数（失败或关闭静默隐藏），`total === 0` 时返回 `null`，`total > 0` 时渲染紧凑柔色胶囊（支持侧边栏折叠态），点击导航至 `#work` 工作台。

---

## 7. 测试与验收计划

- 单元测试（`tests/test_webhooks_engine.py`）：HMAC 验签（含 `sha256=` 与裸 hex、错误签名）、`where` 全操作符与 dunder/下划线路径拒绝、`pick` 16 KiB 截断、`subject_from` 归一化与 200 字符上限、不可信内容围栏防逃逸、密钥文件 `0600` 权限与路径穿越拒绝。
- 数据库与 API 集成测试（`tests/test_webhooks_api_db.py`）：迁移 `2680` 表与索引校验、7 个 v1 操作注册与移动端只读隔离校验、创建/更新/轮换/列表/投递记录查询、以及 `POST /api/webhooks/<id>` 真实 HTTP 端到端（正常投递、未命中 `202 filtered`、重复事件 `duplicate`、主题折叠 `folded`、错误签名 `401`、超大包 `413`）。
- 合规门禁测试：`test_api_v1_document.py`、`test_tool_levels.py`、`test_changelog_fragment_check.py`。
- 前端测试（`web/src/components/webhooks-settings.test.tsx` + 既有 `sidebar.test.tsx`）与 `npm run build` 构建校验。
