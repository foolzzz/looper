# Workstation Super Command Palette 2.0 设计与实现方案（ERD）

## 1. 背景与目标

`CommandPalette`（`⌘K` / `Ctrl+K`）是 Looper 工作台的全局键盘入口。现有实现已支持检索智能体、最近会话、任务、页面导航、设置项与主题切换，但在日常高频操作中仍存在四处断层：

1. **待审批关卡缺少置顶直达入口**：存在待人工审批的阻断关卡时，操作者需要回到侧边栏或逐层切换才能定位。
2. **高频运维动作未收口到快捷命令**：语言切换、手动刷新全池 OAuth 配额以及直达 User Gates / Work Ledger / Schedules / Provider Login Pool 缺少统一动作分组。
3. **多账号配额池不可见、冷却解除路径过深**：在命令面板中无法直接查看各运行时账号剩余额度或冷却状态，也无法一键解除冷却。
4. **数字员工 Playbook 无法即时模糊检索**：已配置 SOP / Playbook 需要进入设置页翻找，无法在 `⌘K` 中按标题、slug 或触发关键词快速定位。

**目标**：在不破坏现有 `CommandPalette` 全部 props 契约（`open`、`onClose`、`onNavigatePage`、`onNavigateWork`、`onOpenSettings`）与既有智能体/会话/任务/导航/设置/主题流程的前提下，将其升级为双语（`zh` / `en`）超级命令面板 2.0，并保证所有新增数据源具备完全静默降级能力。

---

## 2. 总体设计

### 2.1 接口与兼容性

- 组件导出签名与 Props 保持 100% 向后兼容。
- 复用工作台既有模块与设计令牌（`@theme` 语义变量），不引入额外依赖：
  - 双语状态：`useWorkLocale()`、`applyLocale()`（`web/src/lib/i18n.ts`）
  - 待审批计数：`useWaitingGates()`（`web/src/lib/use-waiting-gates.ts`）
  - 多账号配额池：`fetchProviderPoolAccounts`、`pollPoolUsage`、`clearPoolCooldown`（`web/src/lib/api.ts`）
  - 数字员工 Playbook：`listPlaybooks("manager", signal)`（`web/src/lib/api-digital-employees.ts`）

### 2.2 打开时的数据拉取与生命周期

面板打开（`open === true`）时创建单一 `AbortController`，并行发起三路互不阻塞的异步请求：

1. **既有主链路**：`fetchManagerRoster(signal)` → `fetchUnifiedManagerSessions(...)`（保持原有逻辑与去重排序）。
2. **多账号配额池（Best-effort）**：`fetchProviderPoolAccounts(undefined, signal)`，失败或返回非数组时静默回退为空列表。
3. **数字员工 Playbook（Best-effort）**：`listPlaybooks("manager", signal)`，失败或返回非数组时静默回退为空列表。

面板关闭或组件卸载时统一调用 `ctrl.abort()` 并置 `live = false`，防止过期响应回写状态。

### 2.3 检索与匹配策略

- **空查询（默认视图）**：按优先级展示各分组，动态列表（会话、配额池账号、Playbook）在默认视图下做适度条数上限控制，保证常用动作与导航设置项始终可见。
- **有输入查询**：
  - 本地条目采用多词 AND 匹配（忽略大小写），并支持分隔符无关匹配（将 `-`、`_`、`/` 等分隔符归一化，便于用 `incident triage` 命中 `incident-triage` 等 Playbook slug），覆盖 `title`、`subtitle`、`badge` 与双语 `keywords`。
  - 任务搜索维持 `160ms` 防抖调用 `tasksSelect({ selection }, signal)`。

---

## 3. 分组结构与动作清单

按展示优先级从上到下排列：

| 优先级 | 分组 ID | 中文标题 | 英文标题 | 内容与行为 |
| --- | --- | --- | --- | --- |
| 1 | `gates` | 待审批关卡 | Waiting Gates | 仅当 `waitingCount > 0` 时展示高优先级置顶项：`处理 N 个待审批关卡` / `Review N waiting approval gates`（单数为 `gate`），带醒目计数徽标，执行 `onNavigateWork("view/gates")` |
| 2 | `actions` | 快捷动作 | Quick Actions | 1) 语言一键切换：`切换语言：English` / `Switch language: 中文`（调用 `applyLocale(locale === "zh" ? "en" : "zh")`）；<br>2) 配额刷新：`刷新全部多账号配额池` / `Refresh all pooled account quotas`（调用 `pollPoolUsage({})`）；<br>3) 直达 User Gates（`onNavigateWork("view/gates")`）；<br>4) 直达 Work Ledger（`onNavigateWork("view/ledger")`）；<br>5) 直达 Schedules（`onNavigateWork("view/schedules")`）；<br>6) 直达 Provider Login Pool（`onOpenSettings("providers")`） |
| 3 | `agents` | 智能体 | Agents | 既有默认/场景管家进入当前会话与新建会话 |
| 4 | `sessions` | 最近会话 | Recent sessions | 既有跨管家活跃会话列表 |
| 5 | `pool` | 多账号配额池 | Account Pool | 仅当账号列表非空时展示；每项显示运行时徽标（`AGY` / `Claude` / `Codex` / `Grok`）、账号标签及剩余配额百分比或冷却状态指示；选中冷却中账号调用 `clearPoolCooldown(account.account_id)`，否则跳转 `onOpenSettings("providers")` |
| 6 | `playbooks` | 数字员工 Playbook | Playbooks | 仅当 Playbook 列表非空时展示；支持按标题、slug、触发关键词及所需工具模糊检索，选中后跳转 `onOpenSettings("managers")` |
| 7 | `tasks` | 任务 | Tasks | 既有防抖任务检索，选中跳转 `task/<id>` |
| 8 | `navigation` | 导航与设置 | Navigation & settings | 既有页面跳转与全部 Settings 子页（支持中英文关键词检索） |
| 9 | `theme` | 外观主题 | Appearance | 既有浅色 / 柔深色 / 跟随系统主题切换 |

---

## 4. 双语文案规范

- 全部对话容器 `aria-label`、输入框 `placeholder` / `aria-label`、分组标题、动作标题与副标题、状态徽标、空态提示与底部快捷键说明均通过 `useWorkLocale()` 的 `tx(zh, en)` 驱动。
- 为保持既有默认工作台视图与路由集成测试兼容，在 `explicitLocale === null`（未显式设置语言）时，页面与设置导航项保留既有默认标题文案，同时在 `keywords` 中同时索引中文与英文名称；用户通过快捷动作切换到 `en` 或 `zh` 后，所有界面文案立即全量同步切换。

---

## 5. 异常兜底与降级策略

1. **缺失 `WaitingGatesProvider`**：在独立渲染或单测未包裹 Provider 时，`useWaitingGates()` 返回 `null`（或被 mock 抛错时由防御性包装捕获），一律安全回退为 `0`，不渲染置顶审批分组，不影响其余功能。
2. **配额池接口不可用或为空**：`fetchProviderPoolAccounts` 抛错、网络中断或返回空数组时，静默忽略并隐藏 `多账号配额池` 分组，不弹阻塞错误。
3. **Playbook 接口不可用或为空**：`listPlaybooks("manager")` 抛错或返回空数组时，静默忽略并隐藏 `数字员工 Playbook` 分组。
4. **动作执行容错**：`pollPoolUsage({})` 与 `clearPoolCooldown(accountId)` 等异步快捷动作捕获异常，避免在面板关闭后产生未处理的 Promise Rejection。
5. **窗口数据缺失**：当账号尚无有效 `windows.utilization` 数据时，按账号状态回退展示 `已暂停` / `未登录` / `配额未采集`（英文对应 `Paused` / `Signed out` / `Quota pending`），不做误导性 100% 猜测。

---

## 6. 验证方案

1. **单元测试（Vitest）**：`web/src/components/command-palette.test.tsx` 覆盖：
   - 既有智能体/会话/任务检索与跳转回归；
   - 待审批关卡 `count > 0` 时置顶项展示并导航至 `view/gates`，且无 Provider 时安全降级；
   - 语言切换快捷动作在 `zh` 与 `en` 间往返切换并实时刷新全部双语文案；
   - 刷新配额池调用 `/api/v1/provider_pool/poll_usage`，冷却中账号调用 `/api/v1/provider_pool/clear_cooldown`，正常账号跳转 `providers` 设置页；
   - 数字员工 Playbook 按标题、slug、关键词模糊检索并跳转 `managers` 设置页；
   - 配额池与 Playbook 接口失败或返回空数据时的静默优雅降级。
2. **关联集成回归**：运行 `web/src/App.test.tsx` 确认工作台全局 `⌘K` 路由与设置跳转无回归。
3. **前端生产构建**：运行 `npm run build` 确认 TypeScript 类型检查与 Vite 打包零报错。
4. **发布与公开边界检查**：运行 `tests/test_changelog_fragment_check.py`，并扫描 `git diff` 确认无任何内部标识或本机绝对路径泄露。
