# ERD: 工作台全局配额与状态脉冲底栏（含弹出窗口精简外壳）

## 1. 背景与目标

### 背景
- Looper 已支持 `agy`、`claude-code`、`codex`、`grok` 四类运行时的多账号 OAuth 登录池（`provider_pool`），并能通过 `/api/v1/provider_pool/list`、`/api/v1/provider_pool/poll_usage` 与 `/api/v1/provider_pool/clear_cooldown` 查询额度窗口与解除冷却。
- 然而目前配额信息深藏在 **Settings → LLM Providers** 页面中，用户在工作台长时间编排任务或对话时无法随时感知各运行时剩余配额、冷却状态以及全局待审批关卡（User Gates）脉冲。
- 此外，当用户通过 `?popout=1` 在独立窗口打开任务、关卡或预览页面时，外层全局侧栏（`<Sidebar />`）与顶部工作台标签栏（`<WorkTopTabs />`）会占用过多视口空间，影响聚焦体验。

### 目标
1. 在 `web/` 主工作区底部新增高度紧凑（`28px` / `h-7`）的常驻全局状态栏 `<WorkStatusBar />`，兼顾 Warm Paper Light 与 Soft Graphite Dark 双主题。
2. 左侧按运行时展示多账号池的实时额度余量胶囊（如 `AGY 80%`、`Codex 90%`、`Grok 99%`），点击弹出向上详情浮层，支持一键刷新单账号配额、一键解除冷却与直达 `#settings/providers`。
3. 右侧展示全局待审批关卡脉冲胶囊（`WaitingGatesContext`）、全局一键刷新配额按钮与 `中文 / EN` 语言快捷切换按钮。
4. 在 `web/src/App.tsx` 检测 `window.location.search` 中的 `?popout=1`，开启弹出窗口聚焦模式时隐藏外层 `<Sidebar />` 与 `<WorkTopTabs />` 外壳。

---

## 2. 方案设计

### 2.1 组件布局与主题适配
- 容器：`<footer role="contentinfo" aria-label={...}>`，固定在主工作区卡片底部（`relative z-20 flex h-7 shrink-0 items-center justify-between gap-2 border-t border-border/70 bg-background/95 px-2.5 text-[11px] text-muted-foreground select-none`）。
- 仅使用 `web/src/index.css` 中 `@theme` 定义的设计令牌（`background`、`popover`、`border`、`muted`、`accent`、`success`、`warning`、`destructive`、`foreground`），无硬编码色值。
- 当处于 Work 聊天全屏模式（`route.page === "work" && workFullScreen`）时隐藏底栏以保持纯对话全屏；在常规模式与 `?popout=1` 弹出窗口中常驻显示。

### 2.2 左侧区：OAuth 登录池额度胶囊（Quota Headroom Pills）
- **数据获取与轮询**：
  - 复用 `fetchProviderPoolAccounts(undefined, signal)` 单次拉取全部池化账号；
  - 通过 `startPolling(..., 60_000)` 每 60s 静默轮询，组件卸载时自动中止请求并清理定时器；
  - 池为空、接口返回 401/404 或网络失败时静默降级（保留已有数据或空态，不弹窗报错，不中断主界面与既有单测）。
- **分组与排序**：
  - 按固定顺序归组四个运行时：`agy` → `"AGY"`、`claude-code` → `"Claude"`、`codex` → `"Codex"`、`grok` → `"Grok"`；
  - 仅渲染拥有至少 1 个池化账号的运行时胶囊；
  - 浮层内账号按 `priority` 升序、`label` 字典序排列。
- **余量计算与状态点着色口径**：
  - 单个配额窗口剩余率：`remainingPct = 100 - Math.round(clamp(utilization, 0, 1) * 100)`；若窗口 `status === "rejected"` 且 `utilization === null`，按 `0%` 计算。
  - 单个账号瓶颈余量：取该账号所有有效窗口中的最低 `remainingPct`（无有效窗口时为 `null`）。
  - 运行时组级最佳活跃余量（Best Active Headroom）：
    - 仅在 `status === "active"` 的账号中统计；若存在未冷却的活跃账号，优先在这些账号中取各账号瓶颈余量的最大值；若所有活跃账号均处于冷却中，则在全部活跃账号中取最大值。
    - 胶囊显示 `<RuntimeLabel> <N>%`（无已采集窗口时显示 `<RuntimeLabel> —`）。
  - 状态指示点（辅以可读 `aria-label` 与浮层文字，满足色觉无障碍要求）：
    - **红点（`critical` / `bg-destructive`）**：该运行时所有账号均为 `signed_out`，或最佳活跃余量为 `0%`；
    - **琥珀点（`warning` / `bg-warning`）**：最佳活跃余量 `<= 30%`（且 `> 0%`），或存在冷却中的活跃账号，或无活跃账号（如全部 `paused`）；
    - **绿点（`healthy` / `bg-success`）**：存在未冷却的活跃账号且余量 `> 30%`（或尚无窗口数据且无异常）。
- **向上弹出详情浮层（Popover）**：
  - 点击胶囊切换展开向上浮层（`role="dialog"`，`aria-label` 指向对应运行时），支持点击外部或按 `Escape` 关闭。
  - 展示该运行时下每个池化账号的：
    - 名称（`label`）与脱敏提示（`email_hint`）；
    - 状态徽章（活跃 / 冷却中 / 已暂停 / 需重新登录）；
    - 各配额窗口格式化名称、进度条与 `剩余 X% (Y% used)`（英文为 `X% left (Y% used)`）；
    - **一键刷新**：调用 `pollPoolUsage({ account_id })` 并将返回结果合并回本地状态；
    - **一键解除冷却**（仅在 `cooldowns.length > 0` 时显示）：调用 `clearPoolCooldown(account_id)` 并将更新后的账号合并回本地状态；
    - 底部快捷入口按钮：关闭浮层并跳转 `#settings/providers`。

### 2.3 右侧区：实时脉冲与快捷控制
- **待审批关卡脉冲胶囊（Waiting Gates）**：
  - 复用 `useWaitingGates()`（返回 `number | null`）；
  - 仅在 `waitingGates !== null && waitingGates > 0` 时渲染琥珀色可点击按钮（中文 `待审批 N` / 英文 `Gates N`），点击设置 `window.location.hash = "#work/view/gates"`。
- **全局配额刷新按钮**：
  - 仅当至少存在 1 个池化账号时显示；
  - 点击调用 `pollPoolUsage({})`，执行期间禁用并旋转图标，完成后更新列表；失败时静默恢复按钮状态。
- **中/英快捷切换按钮**：
  - 读取 `useWorkLocale()` 的当前语言，显示 `中文` 或 `EN`；
  - 点击调用 `applyLocale(locale === "zh" ? "en" : "zh")`，同步持久化并派发 `LOCALE_EVENT` 刷新全页文案。

### 2.4 弹出窗口精简外壳（`?popout=1`）
- 在 `web/src/App.tsx` 中读取 `const isPopout = new URLSearchParams(window.location.search).get("popout") === "1"`。
- 当 `isPopout === true` 时：
  - 不渲染 `<Sidebar />` 与移动端顶部抽屉 `<header>`；
  - 隐藏 `<WorkTopTabs />`；
  - 移除外层桌面圆角卡片留白，使 `<main>` 与 `<WorkStatusBar />` 铺满整个弹出窗口视口。

---

## 3. 接口与数据结构

复用现有前端类型与 API（位于 `web/src/lib/api.ts`、`web/src/lib/i18n.ts`、`web/src/lib/use-waiting-gates.ts`、`web/src/lib/polling.ts`）：
- `fetchProviderPoolAccounts(providerId?: string, signal?: AbortSignal): Promise<ProviderPoolAccount[]>`
- `pollPoolUsage(params: { provider_id?: string; account_id?: string }): Promise<ProviderPoolAccount[]>`
- `clearPoolCooldown(accountId: string, quotaGroup?: PoolQuotaGroup): Promise<ProviderPoolAccount>`
- `useWaitingGates(): number | null`
- `useWorkLocale()` & `applyLocale(next: Locale): Locale`（`Locale = "zh" | "en"`）
- `startPolling(tick, intervalMs): () => void`

组件内部导出纯聚合辅助类型与函数（便于单元测试覆盖边界条件）：
- `RuntimeQuotaSummary`：
  - `runtime: ProviderPoolAccount["runtime_type"]`
  - `label: string`（`"AGY" | "Claude" | "Codex" | "Grok"`）
  - `accounts: ProviderPoolAccount[]`
  - `remainingPct: number | null`
  - `tone: "healthy" | "warning" | "critical"`
  - `coolingDownCount: number`
  - `allSignedOut: boolean`
- `summarizeRuntimePools(accounts: ProviderPoolAccount[]): RuntimeQuotaSummary[]`

---

## 4. 核心流程

1. **初始挂载与后台轮询**：`<WorkStatusBar />` 挂载后立即调用 `startPolling`，首次触发 `fetchProviderPoolAccounts(undefined, signal)`；后续每 60s（页面可见时）刷新一次。
2. **展开与操作**：用户点击运行时胶囊 → 展开对应 `role="dialog"` 浮层 → 点击单账号刷新或解除冷却 → 触发对应 V1 API 并在成功后就地合并 `accounts` 状态 → 胶囊数字与状态点即时同步更新。
3. **全局操作**：点击右侧待审批胶囊 → 路由到 `#work/view/gates`；点击全局刷新图标 → 触发 `pollPoolUsage({})` 更新全部池化账号；点击语言按钮 → 调用 `applyLocale` 切换全站中英文。
4. **弹出窗口渲染**：访问 `?popout=1#work/task/<id>` 或 `?popout=1#work/view/gates` → `App` 识别 `isPopout` → 跳过 `<Sidebar />` 与 `<WorkTopTabs />`，保留 `<main>` 与 `<WorkStatusBar />`。

---

## 5. 边界与异常兜底

- **接口不可用 / 401 / 404 / 空列表**：捕获所有异常，不写入错误态覆盖主页面，左侧不渲染任何配额胶囊，隐藏全局配额刷新按钮；右侧待审批与语言切换仍正常工作。
- **并发请求竞态与卸载清理**：通过 `AbortSignal` 与 `alive` 标记防止组件卸载后 `setState`；单账号/全局操作分别跟踪 busy 集合，避免重复点击导致并发覆写。
- **异常利用率数值**：对 `utilization` 执行 `[0, 1]` 截断（`Math.max(0, Math.min(1, u))`），避免显示负百分比或大于 100%。
- **移动端 / 窄视口**：左侧胶囊区域设置 `min-w-0 overflow-x-auto`，浮层限制 `max-w-[calc(100vw-1rem)]` 与 `max-h-80 overflow-y-auto`，防止横向溢出或超出视口高度。
- **隐私与安全**：不展示任何原始凭据/Token，仅展示服务端已脱敏的 `label` 与 `email_hint`。

---

## 6. 验收与可观测性

### 单元测试覆盖（`web/src/components/work-status-bar.test.tsx`）
1. AGY / Codex / Grok 多账号分组、瓶颈窗口最低剩余率与最佳活跃余量计算、绿/琥珀/红状态点分级及无窗口降级（`—`）；
2. 浮层点击打开/点击外部关闭/`Escape` 关闭、一键单账号刷新（`pollPoolUsage`）、一键解除冷却（`clearPoolCooldown`）及跳转 `#settings/providers`；
3. 待审批关卡胶囊显示/隐藏与点击跳转 `#work/view/gates`；
4. 中/英文语言快捷切换（`zh` ↔ `en`）；
5. 空池与请求报错时的静默优雅降级；
6. `App` 在 `?popout=1` 下隐藏 `<Sidebar />` 与 `<WorkTopTabs />` 外壳，同时保留主内容与 `<WorkStatusBar />`。

### 回归与构建验证
- `npx vitest run src/components/work-status-bar.test.tsx src/App.test.tsx` 全绿；
- `npm run build`（含 TypeScript 编译与 Vite 生产打包）零错误；
- `uv run --extra test python -m pytest tests/test_changelog_fragment_check.py` 校验变更片段通过。
