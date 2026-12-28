# ERD: Looper N2（v2.17.2）AI-Native「眼和手」标杆实战闭环

- **状态**：已定稿，可供 3 条零文件重叠并行轨道直接进入编码
- **目标版本**：`v2.17.2`（N2）
- **基线提交**：`origin/main`（`85e49b781`，最新数据库迁移 `2920: remote_execution_hosts`）
- **前置依赖**：M1 Contract Gates（Migration `2860`）与 M2 内置共享浏览器 / 批注 / Mode C 桌面服务（Migration `2875` / `2880`）均已合入 `main`
- **适用范围**：
  - **Track A（Migration `2930`）**：内置浏览器自验证据正式接入 Worker 验收与 `ChangePackage` 门禁（`verifier` 断言与证据归档 → `contract_gates` 机读门禁 → 默认兼容非浏览器项目）
  - **Track B**：Desktop/Web 共享内置浏览器 + 页面元素批注端到端零摩擦打磨（修复 Web 帧流契约断点 + Electron/Web 点选框选与局部裁剪预览 + `<2s` 送达回执与 SSE 实时同步 + Worker 改完自动刷新预览）
  - **Track C**：Mode C 真后台桌面操控交互引导、一键复检与安全只读标杆自测（Web/Desktop 7 项 `doctor` 状态灯 + macOS 系统设置一键跳转与即时复检 + 可重复执行的 0 抢焦点 Mode C 安全只读冒烟套件）

---

## 1. 背景、代码实证盘点与核心设计原则

### 1.1 基于 `origin/main` 的代码实证盘点与真实断点

M2 已经搭建了内置共享浏览器、页面批注后端与 Mode C 后台桌面服务的核心基础设施，但在真实日常 dogfooding 实战闭环中仍存在明确的「最后一公里」断点：

| 轨道 | 现有代码实证（`origin/main`） | N2 必须补齐的真实断点 |
| --- | --- | --- |
| **Track A：自验证据接入 `ChangePackage` 门禁** | 1) `looper/agents/browser/verifier.py` 已实现 `run_verification`，采集 AX Snapshot、Console Error、Network 5xx 与整页截图并落盘 `0o600` 证据到 `<runtime_root>/browser/evidence/<run_id>/`，写入 `browser_verification_runs`（Migration `2875`）；<br>2) `looper/agents/contract_gates.py` 与 `looper/db/contract_gates.py`（Migration `2860`）已实现 `repo_merge_policies`、`change_packages` 与确定性 `evaluate_merge_gate_rules`。 | 1) `verifier.py` 仅支持 `expect_no_console_errors` / `expect_no_5xx`，缺少声明式 DOM/AX 断言（如 `text_present`、`role_name_present`、`url_matches`）与标准机读 `browser_verification_evidence` 结构；<br>2) `change_packages` 与 `repo_merge_policies` 均无浏览器自验证据字段，前端/全栈改动的浏览器自验结果无法进入 `ChangePackage` 门禁校验；<br>3) Worker 验收证据（`looper/agents/acceptance_evidence.py`）尚未挂接 `browser_verification_runs` 摘要。 |
| **Track B：共享浏览器与页面元素批注零摩擦闭环** | 1) `desktop/src/core/embedded-browser-manager.ts` 已实现 `WebContentsView` 隔离分区、bounds 同步、人工接管标志、`reloadTab` 与按域 Cookie 注入；<br>2) `looper/agents/browser/annotations.py` 与 `looper/agents/v1_domains/browser_annotations.py` 已落地 `browser.annotation_create/list/update/inject` 与 `untrusted fence` 隔离；<br>3) `web/src/components/embedded-browser-pane.tsx` 已实现基础工具栏、Tab 栏与 Cookie 导入表单。 | 1) **Web 帧流契约失配**：`browser_embedded.py` 的 `browser.embedded_frame` 返回 `{ image_base64, media_type }`，而 `embedded-browser-pane.tsx` 读取 `res.image_data_url`，导致 Web 降级视图无法渲染帧图；<br>2) **Electron IPC 缺口**：`preload-workspace.ts` 缺少 `reloadTab`、`clearDomainCookies`、`startElementPicker` / `cancelElementPicker` 与区域裁剪截图能力；<br>3) **批注前端空白**：`web/src/components/` 尚未实现点选/框选覆盖层、局部裁剪 + CSS/AX 选择器预览浮层、批注抽屉与一键注入按钮；<br>4) **实时反馈断点**：`browser_annotations.py` 未通过 `broadcaster` 广播 `browser.annotation_updated` SSE 事件，且 Worker 改完代码后未触发防抖自动刷新预览 Tab。 |
| **Track C：Mode C 交互引导与安全只读标杆自测** | 1) `looper/agents/browser/desktop/doctor.py` 已实现 7 项非侵入诊断（`launch_agent_plist`、`launchctl_service`、`socket_ipc`、`helper_signature`、`accessibility_permission`、`screen_recording_permission`、`machine_lease`）；<br>2) `desktop/src/core/desktop-service-manager.ts` 已封装 `doctor()`、`installAgent()`、`uninstallAgent()`、`restart()`；<br>3) `web/src/components/work-computer-use-panel.tsx` 已展示会话时间线、待审批项与紧急停止按钮。 | 1) **Preload/IPC 断层**：`preload-workspace.ts` 仅暴露 `desktopService.{status, start, stop}`，未透传 `doctor()`、`installAgent()`、`restart()`，也缺少白名单跳转 macOS 系统设置的 `openSystemSettings(pane)`；<br>2) **Web 面板体检引导不足**：`work-computer-use-panel.tsx` 仅展示 2 枚信任徽章，缺少 7 项可视化状态灯、一键跳转辅助功能/录屏设置与即时复检按钮，且纯 Web 端缺少 `/api/v1/browser/desktop_doctor` 只读端点；<br>3) **缺少可重复标杆冒烟套件**：尚无标准化、安全只读、权限缺失时诚实跳过、授权后验证 0 次抢焦点与急停 100% 生效的 Mode C 冒烟套件。 |

### 1.2 核心设计原则

1. **确定性证据优先，绝不信任自报**：`ChangePackage` 引用的浏览器自验证据优先由服务端按 `run_id` 从 `browser_verification_runs` 回填权威记录，防止调用方伪造 `verdict = "pass"`；所有页面衍生内容入模前继续 100% 经过 `untrusted fence`。
2. **默认兼容与零回归守卫（Default-Off Guard）**：
   - 未启用 `browser.enabled` 或未配置 `require_browser_verification = true` 的项目，Track A 门禁**零拦截、零额外查询**；
   - 不新增任何全局启动或壳层级别的 `/api/v1/*` 请求，确保 `tests/test_gate_pagination_browser.py` 与冻结提示词快照 `tests/test_session_prompt_snapshots.py` 100% 绿灯。
3. **零新增未注册 LLM 调用（遵循 [RFC 0001](../../../rfc/0001-model-uses-are-configurable.md)）**：N2 全部 3 条轨道均为确定性控制面、IPC、前端交互与测试套件，不新增模型调用点。
4. **客户端适配分流（遵循 [RFC 0003](../../../rfc/0003-async-client-adaptation-workflow.md)）**：
   - macOS Desktop（`desktop/`）IPC 与桥接改造已直接纳入 Track B 与 Track C 的确定性边界；
   - iOS（`mobile/ios/`）：不承载 Electron `WebContentsView` 或 macOS Mode C；新增的 `browser.verify_get`、`browser.desktop_doctor` 与 `browser.annotation_updated` SSE 事件对 iOS 完全向后兼容（未知事件静默忽略），服务端合入后按 RFC 0003 确认无需强制同步改动或异步评估只读卡片展示。
5. **公开仓库红线**：所有代码、文档、测试夹具与日志示例均保持公开安全，不包含任何私有路径、内部域名或敏感凭据。

---

## 2. 总体架构与三轨协作关系

```mermaid
flowchart TB
    subgraph TrackB["Track B: 共享浏览器 + 元素批注零摩擦闭环"]
        EB_UI["EmbeddedBrowserPane\n修复帧流字段 + 域名预填 Cookie + 自动刷新"]
        ANN_UI["PageAnnotationOverlay & Drawer\n点选/框选 + 实时裁剪图 + CSS/AX 预览"]
        EB_IPC["Electron Preload/Main\nstartElementPicker + captureRegionCrop + reloadTab"]
        ANN_SSE["browser_annotations + SSE\nbrowser.annotation_updated (<2s 回执)"]
    end

    subgraph TrackA["Track A: 自验证据接入 ChangePackage 门禁 (Migration 2930)"]
        VER["verifier.py\nConsole=0 + Network无5xx + 整页截图 + DOM/AX断言"]
        EVD["browser_verification_evidence\n标准机读验收证明 (服务端回填防伪造)"]
        CG["contract_gates.py\nChangePackage 门禁校验 (默认兼容非浏览器项目)"]
        ACC["acceptance_evidence.py\nWorker 验收证据摘录"]
    end

    subgraph TrackC["Track C: Mode C 引导、一键复检与安全冒烟"]
        DOC_UI["DesktopDoctorChecklist\n7项状态灯 + 一键跳转系统设置 + 即时复检"]
        DOC_IPC["Electron IPC & /api/v1/browser/desktop_doctor\ndoctor / installAgent / restart / openSystemSettings"]
        SMOKE["Mode C 安全只读冒烟套件\nlooper desktop smoke + pytest (0抢焦点 + 急停100%)"]
    end

    EB_UI <--> EB_IPC
    EB_UI <--> ANN_UI
    ANN_UI <--> ANN_SSE
    ANN_SSE -. "Worker 修复完成触发防抖刷新" .-> EB_UI
    VER --> EVD
    EVD --> CG
    VER --> ACC
    DOC_UI <--> DOC_IPC
    DOC_IPC --> SMOKE
```

---

## 3. Track A：内置浏览器自验证据正式接入 Worker 验收与 `ChangePackage` 门禁（Migration `2930`）

### 3.1 `verifier.py` 声明式 DOM/AX 断言与标准证据归档

在 `looper/agents/browser/verifier.py` 中扩展 `run_verification(...)`，保持既有调用签名 100% 向后兼容（新增参数均为可选默认空）：

1. **声明式 DOM/AX 断言（`assertions: Sequence[Mapping[str, Any]] = ()`）**：
   - 基于已采集的 `snap`（`AX Snapshot` 元素列表与 `final_url`）在内存执行确定性校验，支持 5 类零副作用断言：
     - `{"kind": "text_present", "value": "<substr>"}`：页面 AX 元素 name/value 或 title 包含指定文本（大小写不敏感可选）；
     - `{"kind": "text_absent", "value": "<substr>"}`：页面中不得出现指定错误文案（如 `"Unhandled Runtime Error"`）；
     - `{"kind": "role_name_present", "role": "button", "name": "<substr>"}`：存在匹配角色与可访问名称的控件；
     - `{"kind": "url_matches", "value": "<prefix_or_glob>"}`：`final_url` 匹配预期路由模式；
     - `{"kind": "element_count_gte", "role": "<role>", "min_count": 1}`：指定语义角色控件数量达标。
   - 每条断言输出结构化结果 `{ kind, passed, detail }`，任一失败自动追加到 `failed_reasons` 并置 `verdict = "fail"`。
2. **结构化机读证据对象 `browser_verification_evidence`**：
   - 新增纯函数 `build_browser_verification_evidence(run_record: Mapping[str, Any]) -> dict[str, Any]`，产出冻结 Schema v1：

```json
{
  "schema_version": 1,
  "run_id": "bvr_a1b2c3d4e5f6",
  "tab_id": "ebt_0123456789ab",
  "worktree_key": "feat/checkout-ui",
  "target_url": "http://localhost:3000/checkout",
  "final_url": "http://localhost:3000/checkout",
  "verdict": "pass",
  "console_error_cnt": 0,
  "network_error_cnt": 0,
  "network_5xx_cnt": 0,
  "assertions_total": 3,
  "assertions_passed": 3,
  "failed_reasons": [],
  "screenshot_path": "<runtime_root>/browser/evidence/bvr_a1b2c3d4e5f6/fullpage.png",
  "evidence_dir": "<runtime_root>/browser/evidence/bvr_a1b2c3d4e5f6",
  "duration_ms": 842,
  "verified_at": "2026-12-28T10:15:00+00:00"
}
```

   - **安全约束**：`browser_verification_evidence` 仅保存计数、判定、断言结果摘要与受控本地文件路径，**绝不内嵌原始页面 HTML、Cookie、请求头或未围栏页面正文**。

### 3.2 Migration `2930`：`browser_verification_evidence_gate` 完整 DDL 与桥接兼容

新建文件：`looper/db/migrations/browser_verification_evidence_gate.py`
- `name = "browser_verification_evidence_gate"`
- `order = pending_order = 2930`

```sql
ALTER TABLE repo_merge_policies
    ADD COLUMN IF NOT EXISTS require_browser_verification BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS browser_verification_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_repo_merge_policies_browser_paths_array'
    ) THEN
        ALTER TABLE repo_merge_policies
            ADD CONSTRAINT chk_repo_merge_policies_browser_paths_array
            CHECK (jsonb_typeof(browser_verification_paths_json) = 'array');
    END IF;
END $$;

ALTER TABLE change_packages
    ADD COLUMN IF NOT EXISTS browser_verification_run_id TEXT NULL,
    ADD COLUMN IF NOT EXISTS browser_verification_evidence_json JSONB NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_change_packages_browser_evidence_obj'
    ) THEN
        ALTER TABLE change_packages
            ADD CONSTRAINT chk_change_packages_browser_evidence_obj
            CHECK (
                browser_verification_evidence_json IS NULL
                OR jsonb_typeof(browser_verification_evidence_json) = 'object'
            );
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_change_packages_browser_run_id
    ON change_packages (browser_verification_run_id)
    WHERE browser_verification_run_id IS NOT NULL;
```

- **回滚 DDL（`rollback_ddl`）**：
  - `DROP INDEX IF EXISTS idx_change_packages_browser_run_id;`
  - `ALTER TABLE change_packages DROP CONSTRAINT IF EXISTS chk_change_packages_browser_evidence_obj, DROP COLUMN IF EXISTS browser_verification_evidence_json, DROP COLUMN IF EXISTS browser_verification_run_id;`
  - `ALTER TABLE repo_merge_policies DROP CONSTRAINT IF EXISTS chk_repo_merge_policies_browser_paths_array, DROP COLUMN IF EXISTS browser_verification_paths_json, DROP COLUMN IF EXISTS require_browser_verification;`
- **`test_bridge_schema_db.py` 兼容保证**：
  - 仅向 Migration `2860` 的 `repo_merge_policies` 与 `change_packages` 追加带默认值/可空的新列，不创建新 sequence、不修改任何 v2.13 历史表结构或行数据；
  - `pending(conn)` 精确探测 `information_schema.columns` 中 4 个新列是否均存在，确保幂等升级。

### 3.3 `contract_gates.py` 确定性门禁规则与默认兼容语义

1. **服务端权威回填（防伪造）**：
   - `contract_gates.package_submit` 接受可选参数 `browser_verification_run_id: str | None` 与 `browser_verification_evidence: dict | None`；
   - 若传入 `browser_verification_run_id`，服务端通过 `looper/db/embedded_browser.py:get_verification_run(run_id)` 查库验证记录存在并由服务端直接构造权威 `browser_verification_evidence`（覆盖客户端传入的任何自报摘要）；若 `run_id` 不存在，立即返回 `ErrorCode.INVALID`（`browser_verification_run_not_found`）；
   - 同时在 `looper/db/embedded_browser.py` 新增 `get_verification_run(run_id)` 单条查询函数。
2. **门禁评估规则（`evaluate_merge_gate_rules`）**：
   - 在现有「Hard baseline checks（CI / Review）」之后、高风险路径升级之前插入确定性浏览器验收检查：
     - **触发条件**：仅当 `policy.require_browser_verification == True` 且满足以下之一时触发：
       - `policy.browser_verification_paths` 为空（全仓要求）；或
       - `changed_paths` 中至少有 1 个路径命中 `policy.browser_verification_paths`（例如 `["web/src/**", "desktop/src/**"]`）。
     - **默认兼容**：`default_repo_policy(repo)` 中 `require_browser_verification = False`、`browser_verification_paths = []`。未显式开启的仓库或未改动前端/UI 路径的后端 PR **100% 跳过**，零误杀、零回归。
     - **判定表**：
       | 条件 | `gate_decision` | `gate_reasons` |
       | --- | --- | --- |
       | 命中触发条件但 `browser_verification_evidence` 为 `None` | `blocked` | `browser_verification_missing` |
       | `verdict != "pass"` 或 `console_error_cnt > 0` 或 `network_5xx_cnt > 0` 或 `assertions_passed < assertions_total` | `blocked` | `browser_verification_failed` |
       | `verified_at` 距当前时间超过 `MAX_BROWSER_EVIDENCE_AGE_HOURS`（默认 `24`） | `needs_you` | `browser_verification_stale` |
       | 以上全部通过 | 继续后续策略判定 | 无新增阻塞原因 |
3. **Worker 验收证据集成（`looper/agents/acceptance_evidence.py`）**：
   - 在 Worker 任务验收包生成逻辑中新增可选钩子 `collect_browser_verification_summary(task_id, worktree_key)`：仅当 `browser_settings.enabled() and browser_settings.embedded_enabled()` 且库中存在对应自验记录时，将最近一次 `browser_verification_evidence` 附加入验收报告，默认关闭状态下零行为变化。

### 3.4 Track A API 与 CLI 契约

- **扩展既有端点**（全部向后兼容，新增字段均为可选）：
  - `POST /api/v1/browser/verify_run`：请求新增可选 `assertions` 数组，响应新增 `browser_verification_evidence`；
  - `POST /api/v1/contract_gates/policy_set`：请求新增可选 `require_browser_verification: bool`、`browser_verification_paths: string[]`；
  - `POST /api/v1/contract_gates/package_submit`：请求新增可选 `browser_verification_run_id: string | null`、`browser_verification_evidence: object | null`；
  - `RepoMergePolicy` / `ChangePackage` 响应 Schema 补齐上述字段（`policy_get`、`evaluate_merge` 自动透出）。
- **新增只读端点**：
  - `browser.verify_get`（`POST /api/v1/browser/verify_get`，`risk="read"`，`ActionLevel.INSIDE`，`operator_only=True`）：按 `run_id` 查询单条自验记录与机读 `browser_verification_evidence`。
- **CLI 扩展**：`looper browser verify <tab> --url <url> [--assert-text <str>] [--attach-package <package_id>]`。

---

## 4. Track B：Desktop/Web 共享内置浏览器 + 页面元素批注端到端零摩擦打磨

### 4.1 必修真实断点与契约对齐

1. **修复 Web 降级帧流渲染断点（`embedded-browser-pane.tsx`）**：
   - 后端 `browser.embedded_frame` 返回 `{ tab_id, url, title, media_type, image_base64 }`；
   - 前端 `fetchFrame` 兼容解析 `res.image_data_url` 或由 `res.image_base64` + `res.media_type`（默认 `image/png`）拼装 `data:${mediaType};base64,${imageBase64}`，并在 `res.url` / `res.title` 更新时同步 Tab 标题与地址栏，同时记录本地接收时间作为 `frameCapturedAt`。
2. **补齐 Electron 宿主 `EmbeddedBrowserBridge` IPC（`desktop/`）**：
   - 在 `desktop/src/core/embedded-browser-manager.ts`、`desktop/src/main/ipc-embedded-browser.ts`（独立模块，降低 `main.ts` 变更）与 `desktop/src/preload/preload-workspace.ts` 补齐 4 个方法：
     - `reloadTab(tabId: string): Promise<{ ok: boolean; error?: string }>`
     - `clearDomainCookies(profileId: string, domain: string): Promise<{ ok: boolean; removedCount?: number; error?: string }>`
     - `startElementPicker(tabId: string, mode: "element" | "region"): Promise<{ ok: boolean; picked?: PickedPageElement; error?: string }>`
     - `cancelElementPicker(tabId: string): Promise<{ ok: boolean }>`
   - **安全拾取实现细节（Electron `WebContentsView`）**：
     - 仅在操作者显式点击「标注元素」或按 `⌘⇧A` 时，由主进程通过 `webContents.executeJavaScript` 注入隔离的 Shadow DOM 覆盖层（挂在 `document.documentElement` 外层只读浮层，不修改业务节点属性，按 `Esc` 或拾取完成后立即移除）；
     - 点击元素或拖框完成后，收集 `{ cssSelector, axRole, axName, elementTextExcerpt (<=300 chars), viewportRect, pageUrl, pageTitle }`，主进程立即调用 `webContents.capturePage(expandedRect)`（外扩 `24px`，裁剪至视口边界，同时对选区内 `input[type="password"]` 坐标矩形做黑色遮罩打码），返回 PNG `cropDataUrl` 给渲染进程预览，**绝不持久化未提交的草稿截图**。

### 4.2 端到端零摩擦批注回流与 `<2s` 送达回执

1. **新建前端模块（Track B 独占）**：
   - `web/src/lib/api-browser-annotations.ts`：强类型封装 `browser.annotation_create`、`browser.annotation_list`、`browser.annotation_update`、`browser.annotation_inject`；
   - `web/src/components/page-annotation-overlay.tsx`：
     - 在 Web 降级模式下提供画布点选/矩形框选 + 本地 Canvas 裁剪预览；
     - 在 Electron 模式下展示由 `startElementPicker` 返回的实时局部裁剪图预览、`CSS Selector` + `AX role/name` 只读预览气泡（长选择器默认单行截断可展开）、严重度选择（`bug` / `ux` / `copy` / `question`）与批注意见输入框；
     - 提供两个主操作按钮：**「保存批注」** 与 **「保存并发送给 Worker」**（一键串行调用 `annotation_create` → `annotation_inject`，目标总耗时 P95 `< 2000ms`）；
   - `web/src/components/page-annotation-drawer.tsx`：
     - 默认折叠（顶栏显示未处理批注徽章 `N`），点击展开当前 Tab/Worktree 的批注列表（筛选 `open` / `consumed` / `dismissed`）；
     - 支持单条「发送给 Worker」、顶部「批量注入全部未处理（N）」与单条「忽略（Dismiss）」；
     - 每条已消费批注展示送达渠道徽章（`Live Worker` / `Session Queue`）与消费时间。
2. **SSE 实时同步（`looper/agents/v1_domains/browser_annotations.py`）**：
   - 在 `annotation_create`、`annotation_update`、`annotation_inject` 成功后，调用 `broadcaster.publish_topic("browser.annotation_updated", payload, task_id=...)` 广播事件：
     ```json
     {
       "action": "created | updated | injected",
       "worktree_key": "feat/checkout-ui",
       "tab_id": "ebt_0123456789ab",
       "annotation_ids": ["bta_..."],
       "status": "open | consumed | dismissed",
       "delivery_channel": "live_worker | session_queue | none",
       "target_dispatch_id": "lw_...",
       "consumed_at": "2026-12-28T10:16:00+00:00"
     }
     ```
   - `embedded-browser-pane.tsx` 与 `page-annotation-drawer.tsx` 订阅 `realtimeHub.subscribe(["browser.annotation_updated"], ...)`，实现多窗口/分屏间的秒级状态同步，零轮询开销。
3. **Worker 改完自动刷新预览 Tab**：
   - `embedded-browser-pane.tsx` 工具栏新增「改完自动刷新」小开关（默认开启，持久化到 `localStorage` 按 `worktreeKey` 记忆）；
   - 订阅 `realtimeHub` 的 `task.activity` 事件：当匹配当前 `taskId` 的 Worker 完成一轮改动（事件类型为轮次完成/提交完成）且满足：
     - `autoRefreshOnFix === true`；
     - `activeTab !== null && !activeTab.humanControl`（人工接管态严格抑制，绝不打断用户正在填表或登录）；
     - `!annotating`（正在标注时不打断）；
   - 经 `800ms` 防抖合并后自动调用 `bridge.reloadTab(activeTab.tabId)`（Desktop）或 `fetchFrame(activeTab.tabId)`（Web），并弹出可关闭轻量提示「Worker 已更新，预览已自动刷新」。
4. **按域名 Cookie 导入体验打磨**：
   - 打开 Cookie 面板时，自动将当前 `activeTab.url` 的合法 `hostname`（排除空/通配符）预填至输入框；
   - 展示当前 Profile 已导入的域名清单（调用既有 `/api/v1/browser/cookie_import_list`，仅显示域名、条数与更新时间，严禁回显 Cookie 值），支持按域名一键「刷新」与「清空」。

### 4.3 Track B 独立 UX Evaluator 规范对齐

- **导航与信息密度**：不新增 L1/L2 导航入口，复用现有 Work Split Pane 的 `Browser` Inspector Tab；批注抽屉与 Console/Network DevTools 抽屉默认全部折叠；
- **可关闭与可操作提示**：送达回执、自动刷新通知、错误告警均带显式关闭按钮（`X`），无活跃 Worker 时给出明确降级说明（已入队绑定 Session）；
- **双语与明暗色**：全部文案使用 `useWorkLocale().tx(zh, en)`，全部配色使用设计系统语义 Token（禁止硬编码 hex/rgb 浅色背景）；
- **Browser Stand-in 守卫**：仅在挂载 `Browser` Tab 时懒加载，不向应用启动路径新增任何 `/api/v1/*` 请求。

---

## 5. Track C：Mode C 真后台桌面操控交互引导、一键复检与安全只读标杆自测

### 5.1 Web/Desktop 面板 7 项 `doctor` 可视化状态灯与一键引导

1. **Electron IPC 与白名单系统设置跳转（`desktop/`）**：
   - 新增独立注册模块 `desktop/src/main/ipc-desktop-doctor.ts`（挂入 `main.ts` 仅 1 行注册），并在 `desktop/src/preload/preload-workspace.ts` 的 `desktopService` 下新增 4 个方法：
     - `doctor(): Promise<DesktopDoctorReport>` → 转发 `desktopServiceManager.doctor()`
     - `installAgent(): Promise<DesktopAgentActionResult>` → 转发 `desktopServiceManager.installAgent()`
     - `restart(): Promise<DesktopAgentActionResult>` → 转发 `desktopServiceManager.restart()`
     - `openSystemSettings(pane: "accessibility" | "screen_recording"): Promise<{ ok: boolean; error?: string }>`
   - **安全白名单映射（防任意 URL scheme 滥用）**：
     - `"accessibility"` → `x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility`
     - `"screen_recording"` → `x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture`
     - 任何其他 `pane` 值直接返回 `{ ok: false, error: "unsupported_settings_pane" }`，绝不将未校验字符串传给 `shell.openExternal`。
2. **服务端只读诊断端点（供纯 Web 客户端复用）**：
   - 在 `looper/agents/v1_domains/browser.py` 的 `DESKTOP_OPERATIONS`（受 `browser.enabled && browser.desktop` 门控）新增：
     - `browser.desktop_doctor`（`POST /api/v1/browser/desktop_doctor`，`risk="read"`，`ActionLevel.INSIDE`，`operator_only=True`）；
     - 内部经 `asyncio.to_thread(run_doctor)` 调用既有 `looper/agents/browser/desktop/doctor.py`，返回结构化 7 项体检报告（脱敏本机路径细节仅保留展示所需字段，不暴露环境变量）。
3. **前端可视化体检组件（`web/src/components/desktop-doctor-checklist.tsx`）**：
   - 嵌入 `web/src/components/work-computer-use-panel.tsx` 顶部状态区（取代原先仅 2 枚静态信任徽章的简化展示）：
     - **默认去噪策略**：7 项全绿时默认折叠为单行状态条「Mode C 环境就绪（7/7）」+「展开详情」+「复检」按钮；任意一项为 `fail` / `warn` 时自动展开异常项列表；
     - **7 项状态灯与一键修复动作映射**：

| Doctor Check ID | 状态灯文案（中 / 英） | 缺失/异常时的一键引导动作 |
| --- | --- | --- |
| `launch_agent_plist` | LaunchAgent 配置 / LaunchAgent Plist | Desktop：点击「一键安装服务」（`installAgent`）；Web：一键复制 `looper desktop install-agent` |
| `launchctl_service` | 后台守护进程 / Aqua Daemon | Desktop：点击「重启服务」（`restart`）；Web：复制 `looper desktop restart` |
| `socket_ipc` | 本地 Socket 通信 / Local Socket IPC | 显示延迟 ms；不可达时触发「重启服务」 |
| `helper_signature` | Helper 代码签名 / Helper Code Signature | 显示 `bundle_id` 与签名状态；异常时引导「重新安装并签名」 |
| `accessibility_permission` | 辅助功能权限 / Accessibility (AX) | **重点引导**：Desktop 点击「打开系统设置」直达 Privacy > Accessibility + 并排「立即复检」按钮（无需敲命令行） |
| `screen_recording_permission` | 屏幕录制权限 / Screen Recording | Desktop 点击「打开系统设置」直达 Privacy > Screen Recording +「立即复检」按钮 |
| `machine_lease` | 机器独占租约 / Machine Lease | 显示空闲或占用者 `session_id`；卡住时提供「释放租约」按钮 |

   - **窗口回焦自动复检**：当用户点击「打开系统设置」切出 `Looper.app` 授予 Accessibility 权限并切回窗口（`window` `focus` 事件触发，1 秒节流）时，组件自动执行一次 `doctor()` 复检，权限灯秒级转绿。

### 5.2 可重复执行的真后台不抢焦点 Mode C 安全只读标杆冒烟套件

新增 `looper/agents/browser/desktop/smoke.py`、CLI 子命令 `looper desktop smoke [--json] [--target-bundle com.apple.finder]` 与测试文件 `tests/test_desktop_mode_c_smoke.py`：

1. **前置权限与环境门控（诚实跳过，绝不伪造绿灯）**：
   - 第一步调用 `run_doctor()`；
   - 若满足任一阻断条件：
     - `platform != "darwin"` → `status = "skipped"`, `skipped_reason = "non_darwin"`
     - `socket_ipc.ok == False` → `status = "skipped"`, `skipped_reason = "service_unreachable"`
     - `accessibility_permission.ok == False` → `status = "skipped"`, `skipped_reason = "missing_accessibility_permission"`
   - 返回结构化报告 `{ ok: True, status: "skipped", skipped_reason, checks: [], doctor, remediation }`：
     - CLI 清晰打印跳过原因与下一步授权指引；
     - Pytest 真机用例（`@pytest.mark.macos_live`）显式调用 `pytest.skip(skipped_reason)`，符合「skipped test is not a pass」规范。
2. **授权后执行的 4 项安全只读 + 急停冒烟断言**：
   - **安全白名单约束**：仅允许只读目标 App（默认 `com.apple.finder`），启动前经 `policy.py` 校验绝不是浏览器/终端/IDE/密码管理器，全程**零写动作**（绝不执行 `click`/`type`/`press`）。
   - **Case 1（0 次抢占前台焦点）**：
     - 采样测试前前台应用 `frontmost_before`（经 AppleScript/AppKit 只读查询 `NSWorkspace.shared.frontmostApplication.bundleIdentifier`）；
     - 通过 `DesktopClient` 对目标 App 连续执行 3 次后台只读观察（`list_windows` + `get_app_state` + `observe`）；
     - 每次调用前后采样 `frontmost_bundle_id`，统计 `foreground_steals`，硬断言 **`foreground_steals == 0`**（若用户在测试中途手动切了其他前台 App，标记 `operator_switched_app = True` 并说明）；
   - **Case 2（浏览器硬排除负向校验）**：
     - 尝试对 `com.google.Chrome` 发起后台观察，硬断言策略层返回 `code == "browser_app"`；
   - **Case 3（后台只读可观测性校验）**：
     - 断言 `get_app_state` 返回有效 `observation_id` 与窗口元数据，且未触发任何 `requires_foreground` 弹窗；
   - **Case 4（急停按钮 100% 生效）**：
     - 在独立临时租约会话中发送 `stop` / `SIGUSR1` 急停信号，计时并硬断言：
       - 急停完成耗时 `< 200ms`；
       - 旧会话 capability token 立即失效（再次请求被拒绝）；
       - 机器租约立即恢复 `idle`，服务重新响应 `health`。
3. **CI 离线确定性测试 + 本机真机标杆自测双轨**：
   - `tests/test_desktop_mode_c_smoke.py` 包含：
     - **CI 必跑单测（`SimulatedDesktopDriver`）**：覆盖权限缺失跳过分支、0 抢焦点统计、浏览器硬排除、急停 `<200ms` 与租约吊销；
     - **本机真机标杆用例（`@pytest.mark.macos_live`）**：连接本机 `com.looper.desktop` 执行真实 AX 只读 + 急停验证，输出结构化 JSON 证据供发版验收。

---

## 6. 三条并行实现轨道精确文件边界表（零文件冲突）

### 6.1 独占文件所有权矩阵

| 轨道 | 建议分支 | 独占新增 / 修改文件（绝对零重叠） | 禁止触碰范围 |
| --- | --- | --- | --- |
| **Track A**（自验证据接入 Worker 验收与 `ChangePackage` 门禁，Migration `2930`） | `codex/n2-track-a-browser-evidence-gate` | `looper/db/migrations/browser_verification_evidence_gate.py`（Migration `2930`）<br>`looper/db/contract_gates.py`<br>`looper/db/embedded_browser.py`（仅新增 `get_verification_run`）<br>`looper/agents/browser/verifier.py`<br>`looper/agents/browser/cli_commands.py`（仅扩展 `verify` 子命令参数）<br>`looper/agents/contract_gates.py`<br>`looper/agents/acceptance_evidence.py`<br>`looper/agents/v1_domains/contract_gates.py`<br>`looper/agents/v1_domains/browser_embedded.py`（仅扩展 `verify_run` 与新增 `verify_get`）<br>`tests/test_browser_verification_evidence_gate.py`<br>`tests/test_browser_verification_evidence_gate_db.py`<br>`changes/n2-track-a-browser-evidence-gate.md` | `desktop/`、`web/`、`looper/agents/browser/annotations.py`、`looper/agents/browser/desktop/` |
| **Track B**（Desktop/Web 共享浏览器 + 元素批注零摩擦闭环） | `codex/n2-track-b-browser-annotations-ux` | `desktop/src/core/embedded-browser-manager.ts`<br>`desktop/src/core/embedded-browser-manager.test.ts`<br>`desktop/src/main/ipc-embedded-browser.ts`（新建独立 IPC 注册模块）<br>`looper/agents/v1_domains/browser_annotations.py`（仅新增 `browser.annotation_updated` SSE 广播）<br>`web/src/lib/api-browser-annotations.ts`<br>`web/src/components/embedded-browser-pane.tsx`<br>`web/src/components/embedded-browser-pane.test.tsx`<br>`web/src/components/page-annotation-overlay.tsx`<br>`web/src/components/page-annotation-drawer.tsx`<br>`web/src/components/page-annotation-overlay.test.tsx`<br>`tests/test_browser_annotations_sse.py`<br>`changes/n2-track-b-browser-annotations-ux.md` | `looper/db/migrations/`、`looper/agents/contract_gates.py`、`desktop/src/core/desktop-service-manager.ts`、`web/src/components/work-computer-use-panel.tsx`、`looper/agents/browser/desktop/` |
| **Track C**（Mode C 7 项权限引导、一键复检与安全只读冒烟套件） | `codex/n2-track-c-desktop-doctor-ui-smoke` | `looper/agents/browser/desktop/smoke.py`<br>`looper/agents/browser/desktop/cli_commands.py`（仅新增 `smoke` 子命令）<br>`looper/agents/v1_domains/browser.py`（仅新增 `browser.desktop_doctor` 只读端点）<br>`desktop/src/core/desktop-service-manager.ts`（如需补充 `openSystemSettings` helper）<br>`desktop/src/main/ipc-desktop-doctor.ts`（新建独立 IPC 注册模块）<br>`web/src/components/desktop-doctor-checklist.tsx`<br>`web/src/components/desktop-doctor-checklist.test.tsx`<br>`web/src/components/work-computer-use-panel.tsx`<br>`web/src/components/work-computer-use-panel.test.tsx`<br>`tests/test_desktop_mode_c_smoke.py`<br>`changes/n2-track-c-desktop-doctor-ui-smoke.md` | `looper/db/migrations/`、`looper/agents/contract_gates.py`、`desktop/src/core/embedded-browser-manager.ts`、`web/src/components/embedded-browser-pane.tsx` |

### 6.2 共享薄登记点（按独立块追加，零逻辑冲突）

以下 4 个薄入口文件由对应轨道仅做 1–5 行声明式追加，合并顺序无关：

| 共享薄登记点 | 涉及轨道 | 精确变更范围（互不重叠） |
| --- | --- | --- |
| `desktop/src/main/main.ts` | Track B、Track C | Track B 调用 `registerEmbeddedBrowserIpc(...)`；Track C 调用 `registerDesktopDoctorIpc(...)`（各占 1 行注册调用） |
| `desktop/src/preload/preload-workspace.ts` | Track B、Track C | Track B 仅扩展 `embeddedBrowser` 对象块；Track C 仅扩展 `desktopService` 对象块 |
| `tests/operation_levels.json` | Track A、Track C | 按字母序追加：Track A 追加 `browser.verify_get`；Track C 追加 `browser.desktop_doctor`（均为 `INSIDE` 只读操作） |
| `looper/cli.py` | Track A、Track C | Track A 仅给 `looper browser verify` 增加 `--assert-text`/`--attach-package`；Track C 仅给 `looper desktop` 增加 `smoke` 子命令 |

> 注：本次新增的 2 个 API（`browser.verify_get`、`browser.desktop_doctor`）均为只读操作，无需改动 `looper/agents/mobile_auth.py` 的写操作拒绝列表。

---

## 7. 受影响测试、快照与独立 UX 审计清单

### 7.1 必须验证的既有与新增测试清单

| 维度 | 测试文件 / 命令 | 验证目标 |
| --- | --- | --- |
| **Track A 门禁与数据库** | `uv run --extra test python -m pytest tests/test_browser_verification_evidence_gate.py tests/test_browser_verification_evidence_gate_db.py tests/test_contract_gates.py tests/test_contract_gates_db.py tests/test_embedded_browser_db.py` | 声明式断言判定、服务端回填防伪造、默认非浏览器项目零回归、Migration `2930` 幂等与回滚 |
| **桥接与快照守卫** | `uv run --extra test python -m pytest tests/test_bridge_schema_db.py tests/test_session_prompt_snapshots.py tests/test_browser_settings_default_off.py tests/test_desktop_default_off.py` | Migration `2930` 与历史桥接库 100% 兼容、默认关闭下提示词快照与工具集零漂移 |
| **Track B 前端与 Desktop 单测** | `cd web && pnpm test -- embedded-browser-pane page-annotation-overlay`；`cd desktop && pnpm test -- embedded-browser-manager`；`uv run --extra test python -m pytest tests/test_browser_annotations_db.py tests/test_browser_annotations_sse.py` | 帧流 `image_base64` 渲染、点选/框选预览、一键注入 SSE 回执、自动刷新防抖与人工接管抑制 |
| **Track C 体检与冒烟套件** | `cd web && pnpm test -- desktop-doctor-checklist work-computer-use-panel`；`cd desktop && pnpm test -- desktop-service-manager`；`uv run --extra test python -m pytest tests/test_desktop_doctor.py tests/test_desktop_background_delivery.py tests/test_desktop_mode_c_smoke.py` | 7 项状态灯渲染、白名单系统设置跳转、权限缺失诚实跳过、SimulatedDriver 0 抢焦点与急停 `<200ms` |
| **Browser Stand-in 守卫** | `uv run --extra test python -m pytest tests/test_gate_pagination_browser.py` | 确保 Track B/C 前端改动未向全局启动路径引入任何新的 `/api/v1/*` 请求 |
| **真机标杆自测（可选/发版前）** | `looper desktop smoke --json`；`uv run --extra test python -m pytest -m macos_live tests/test_desktop_mode_c_smoke.py` | 本机授权 Accessibility 后实盘验证 0 次抢占前台焦点与急停 100% 生效 |

### 7.2 独立 UX Evaluator 审计清单（Track B & Track C 合并前硬门禁）

- [ ] **L1/L2 导航清晰度**：未增加冗余顶级导航；共享浏览器与 Mode C 体检均保留在既有 Work Split Pane Inspector Tab 内；
- [ ] **注意力去噪**：Console/Network DevTools 抽屉、批注抽屉与「全绿状态的 7 项 Mode C 体检清单」默认折叠，仅异常或有待处理批注时高亮展开；
- [ ] **可关闭且可操作的提示**：批注送达回执、自动刷新提示、权限缺失引导条全部提供显式关闭按钮与一步直达操作（打开系统设置 / 立即复检 / 交还控制权）；
- [ ] **双语与明暗色一致**：Track B/C 所有新增文案完整覆盖 `zh`/`en`，无硬编码亮色背景或低对比度文字；
- [ ] **已构建产物核验**：前端合入后重新构建 `web/dist`，并通过无头浏览器截图核验亮/暗双主题渲染。

---

## 8. 量化验收指标与降级兜底方案

### 8.1 量化验收指标

| 轨道 | 核心指标 | 目标阈值 | 验证方式 |
| --- | --- | --- | --- |
| **Track A** | 非浏览器项目门禁误杀率 | `0%`（100% 跳过） | `test_browser_verification_evidence_gate.py` |
| **Track A** | 浏览器自验证据归档与服务端回填延迟 | P95 `< 500ms`（不含页面加载本身） | `test_browser_verification_evidence_gate_db.py` |
| **Track A** | 伪造 `verdict=pass` / 缺失证据拦截率 | `100%` 阻断 | 负向单测（无效 `run_id` / 失败 `verdict` / `console_error_cnt > 0`） |
| **Track B** | 元素批注创建 → Worker 注入送达回执延迟 | P95 `< 2000ms` | `test_browser_annotations_sse.py` + 本地联调计时 |
| **Track B** | Web 降级模式帧流渲染成功率 | `100%`（修复 `image_base64` 契约后） | `embedded-browser-pane.test.tsx` |
| **Track B** | 人工接管态（`humanControl=true`）自动刷新误触发次数 | `0` 次 | `embedded-browser-pane.test.tsx` |
| **Track C** | `looper desktop doctor` 7 项体检响应时间 | P95 `< 1500ms` | `test_desktop_doctor.py` + 实测 |
| **Track C** | Mode C 安全只读冒烟前台焦点抢占次数 | `0` 次（`foreground_steals == 0`） | `looper desktop smoke --json` |
| **Track C** | 一键急停（`stop` / `SIGUSR1`）生效时间与成功率 | `< 200ms`，`100%` 吊销租约 | `test_desktop_mode_c_smoke.py` |

### 8.2 降级与兜底方案

| 故障 / 边界场景 | 降级兜底策略 | 用户可见反馈 |
| --- | --- | --- |
| 未开启 `browser.enabled` 或项目未启用浏览器门禁 | Track A 门禁直接放行；Track B/C 面板维持既有「未开启」引导卡片，零后台轮询 | 无打扰，既有流程零变更 |
| 页面批注注入时当前 Worktree 无活跃 Live Worker | `browser_annotations.inject_annotations` 自动回落到绑定 `session_key` 对话队列（`delivery_channel = "session_queue"`）；若发送失败原子补偿回滚批注状态为 `open` | 状态条明确提示「已加入会话队列，下次对话自动带入」 |
| Electron 桌面宿主不可用（纯浏览器/远程访问） | Track B 自动降级为 Web 帧流 + Canvas 框选裁剪；Track C 通过 `/api/v1/browser/desktop_doctor` 展示 7 项状态并提供一键复制 CLI 命令 | 顶栏徽章显示「Web 共享帧流」或「需桌面端唤起设置」 |
| macOS Accessibility / Screen Recording 权限未授予 | Mode C 写/观察动作保持安全拒绝；`looper desktop smoke` 与 pytest 真机测试诚实返回 `status = "skipped"`；UI 面板自动展开缺失项并提供一键跳转系统设置 + 回焦自动复检 | 红色状态灯 + 「打开系统设置」与「立即复检」按钮 |
| 任一 N2 能力线上出现异常需紧急止损 | Track A 可通过 `repo_merge_policies.require_browser_verification = false` 瞬时关闭门禁；Track B/C 分别受 `browser.embedded.enabled`、`browser.annotations.enabled`、`browser.desktop` 开关独立回滚，无需回退数据库迁移 | 关闭后立即恢复 M2/默认基线行为 |
