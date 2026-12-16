# 工作台 Composer 斜杠命令、@ 分类补全与 Diff 审阅进度 / Send-to-Steer

- **状态**: 已实现
- **影响范围**: `web/src/components/composer-autocomplete.tsx`、`web/src/components/work-diff-viewer.tsx` 及对应 Vitest 单测
- **兼容性约束**: 严格保持 `computeComposerSuggestions(draft, caret, mode, mentions)` 4 参数调用签名与 `WorkDiffViewer` Props 100% 向后兼容，不修改 `chat-composer.tsx`、`work.tsx` 与 `work-split-pane.tsx`

---

## 1. 背景与目标

当前 Web 工作台在高频研发协作场景下存在两处明显交互断点：

1. **输入补全覆盖不足且缺少语义分层**：
   - `composer-autocomplete.tsx` 仅内置 3 条 Manager 命令（`/new`、`/status`、`/stop`）与 3 条 Task 命令（`/stop`、`/done`、`/pause`），仅支持英文命令前缀精确匹配，未覆盖脑爆圆桌（`/brainstorm`）、快速组队（`/squad`）、会话分叉/归档（`/fork`、`/archive`）、Playbook 检索（`/playbook`）、待审批关卡（`/gates`）以及任务级中段纠偏（`/steer`）、自动修复（`/autofix`）、改动评审（`/diff`）、协作室（`/room`）等高频入口。
   - `@` 引用补全所有条目统一渲染为文件夹图标，缺乏角色（Role）、Playbook、文件、项目/任务的视觉区分，且弹窗缺少键盘操作提示。
2. **多文件代码 Diff 审阅缺少进度记忆与即时纠偏入口**：
   - `work-diff-viewer.tsx` 支持 Unified/Split 切换与批量行级评论回传，但在改动文件较多时无法标记「已阅」或跳转到下一个未阅文件，且刷新后缺乏基于内容签名的审阅状态失效机制。
   - 行级评审意见目前只能通过常规 `sendChat` 发送；当任务正在运行中时，用户希望一键通过中段纠偏通道即时插话，同时在任务空闲或后端未开启纠偏接口时无感降级到常规对话发送。

本设计目标是在零破坏现有调用方的前提下，补齐上述两类工作台核心交互并完整覆盖中英双语。

---

## 2. 方案设计

### 2.1 Composer 命令与 `@` 引用分类补全

#### 数据模型扩展（向后兼容）

```ts
export type ComposerSuggestionCategory =
  | "command"
  | "role"
  | "playbook"
  | "file"
  | "project"
  | "task";

export interface ComposerSuggestion {
  id: string;
  kind: "slash" | "mention";
  category?: ComposerSuggestionCategory;
  label: string;
  insertText: string;
  description: string;
  keywords?: string[];
}

export interface ComposerMentionItem {
  id: string;
  category?: ComposerSuggestionCategory;
  label: string;
  insertText: string;
  description: string;
  keywords?: string[];
}
```

#### 双语命令表

通过 `useWorkLocale()`（组件层）与显式语言判断（纯函数层，支持可选第 5 参数 `locale?: Locale`，缺省跟随 `isExplicitEnglish() ? "en" : "zh"` 以保持工作台中文优先与显式英文即时切换一致）提供完整双语描述：

- **Manager 模式（9 条）**：`/new`、`/status`、`/stop`、`/brainstorm`、`/squad`、`/fork`、`/archive`、`/playbook`、`/gates`。
- **Task 模式（7 条）**：`/stop`、`/done`、`/pause`、`/steer`、`/autofix`、`/diff`、`/room`。

#### 匹配与防误拦截策略

1. **精确命令放行**：若输入内容（忽略大小写）已与当前模式的任一命令完全一致（如 `/stop`、`/new`），直接返回 `null`，避免拦截用户按 `Enter` 直接发送。
2. **两级匹配排序**：
   - 仅输入 `/` 时返回当前模式全部命令。
   - 存在命令名 `label` 前缀匹配时（如 `/st` 命中 `/status`、`/stop`，`/sq` 命中 `/squad`），优先返回前缀匹配集合，避免被无关描述子串污染并保持既有精确前缀行为。
   - 无前缀命中时，对 `label`、中英文 `description` 与 `keywords` 执行模糊子串匹配（如 `/脑`、`/round` 命中 `/brainstorm`，`/fix` 命中 `/autofix`，`/审批` 命中 `/gates`）。
3. **`@` 引用自动分类推断**：当 `ComposerMentionItem.category` 省略时，按顺序推断：
   - `@planner` / `@worker` / `@reviewer`（或 `id` 以 `role:` 开头）→ `"role"`；
   - `label` / `insertText` / `id` 以 `playbook:` 开头 → `"playbook"`；
   - `label` 或 `insertText` 包含 `/` 或 `.`（不检查 `description`，避免项目路径描述被误判为文件）→ `"file"`；
   - 其余默认 → `"project"`。

#### 弹窗 UI 升级

- 顶部增加低视觉权重快捷键提示条：`↑↓ 选择 · Tab/Enter 补全 · Esc 关闭` / `↑↓ Navigate · Tab/Enter Complete · Esc Close`。
- 按 `category` 渲染对应 Lucide 图标：`"command"` → `Terminal`、`"role"` → `Users`、`"playbook"` → `BookOpen`、`"file"` → `FileCode2`、`"project"` / `"task"` → `Folder`。
- 选项列表设置 `max-h-64 overflow-y-auto`，避免多条命令撑破窄视口。

---

### 2.2 Diff 逐文件审阅进度与签名持久化

#### 确定性内容签名

每个改动文件生成确定性签名：

```ts
export function diffFileSignature(
  file: Pick<TaskDiffFile, "status" | "additions" | "deletions" | "patch">,
): string {
  return `${file.status}:${file.additions}:${file.deletions}:${file.patch.length}`;
}
```

#### 存储键与失效机制

- 持久化键：`sessionStorage` 下的 `looper.diff.viewed:${taskId}`，值为 `Record<filePath, signature>` 的 JSON 映射。
- 判断文件是否已阅：`viewedMap[file.path] === diffFileSignature(file)`。
- **自动失效**：当用户点击刷新或任务产生新提交导致文件 `status`、`additions`、`deletions` 或 `patch.length` 任一字段变化时，签名不再匹配，该文件自动恢复为未阅状态，无需人工清理。
- **存储降级**：`sessionStorage` 读取与写入全部包裹 `try/catch`，隐私模式或配额受限时退化为内存态，不影响页面渲染。

#### 交互流

1. 顶栏进度徽章：展示 `已审阅 X / Y` / `Viewed X / Y`；全量审阅完成后切换为成功语义色。
2. 顶栏 `下一未阅` / `Next unviewed` 按钮：当存在未阅文件时显示，按当前选中文件之后的循环顺序定位并切换到下一未阅文件。
3. 文件吸顶标题栏 `已阅` / `Viewed` 勾选框：勾选后写入当前文件签名并自动跳转至下一未阅文件（若仍存在）；取消勾选则移除该文件记录并停留在当前文件。
4. 侧边文件列表：已阅文件显示 `Check` 图标及辅助语义标签，不单靠颜色传递状态。

---

### 2.3 批量行级评审意见 `发送并纠偏 (Send & Steer)`

在行级评论底栏保留既有主按钮「发送给智能体修改」（调用 `sendChat`），并新增次级动作按钮 **「发送并纠偏」 / 「Send & Steer」**：

1. **主通道**：调用 `callV1("/api/v1/operator_chat/steer", { session_id: \`task-chat:${taskId}\`, message: formattedReview })`。
   - 成功（且非 `needs_confirmation`）：清空暂存评论、展示明确状态反馈（通过中段纠偏发送），并回调 `onSentToAgent?.()`。
2. **优雅回退**：当纠偏接口返回错误（如任务空闲、运行态不支持中段输入、旧版服务端无此接口或网络异常）或返回 `needs_confirmation` 时，自动回退调用 `sendChat(formattedReview, sessionId, randomId(), target)`。
   - 回退成功：清空暂存评论、展示明确回退反馈（已回退为常规对话发送），并回调 `onSentToAgent?.()`。
   - 双通道均失败：保留已暂存评论不丢失，展示具体错误信息供重试。

---

## 3. 边界与异常兜底

- **精确命令与中文输入法（IME）**：精确命令返回 `null` 确保 `Enter` 直接提交；`ChatComposer` 既有 `isComposing` 守卫保持有效。
- **空 Diff / 二进制文件 / 任务切换**：空文件列表不展示进度徽章与跳转按钮；切换 `taskId` 时重新加载对应任务的 `sessionStorage` 审阅记录并重置提示态。
- **仅剩 1 个未阅文件或全部已阅**：勾选最后一个未阅文件后保持当前视图，隐藏 `下一未阅` 按钮，进度徽章显示 `N / N`。
- **回退状态可见性**：发送成功清空 `comments` 后，底栏仍通过 `role="status"` 提示条展示发送通道结果，用户可手动关闭或在新增评论时自动清除。

---

## 4. 验证计划

1. 新增 `web/src/components/composer-autocomplete.test.tsx`，覆盖：
   - Manager / Task 全量扩展命令；
   - 英文与中文关键词模糊检索（如 `/脑`、`/round`、`/sq`、`/fix`）；
   - 精确命令（`/stop`、`/new`、`/diff` 等）不拦截；
   - 中英双语描述与快捷键提示栏切换；
   - `@` 引用分类自动推断与对应分类图标渲染。
2. 扩展 `web/src/components/work-diff-viewer.test.tsx`，覆盖：
   - 审阅进度徽章、勾选 `已阅` 自动跳转下一未阅文件、`sessionStorage` 持久化；
   - 文件 `patch` 变更后基于签名的自动失效；
   - `下一未阅` 跳转导航；
   - `发送并纠偏` 主通道成功、失败自动回退 `sendChat`，以及双失败保留评论。
3. 运行 `npx vitest run src/components/composer-autocomplete.test.tsx src/components/work-diff-viewer.test.tsx src/components/rich-composer.test.tsx` 与 `npm run build` 验证零报错与向后兼容。
