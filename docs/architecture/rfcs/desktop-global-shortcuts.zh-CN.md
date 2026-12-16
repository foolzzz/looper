# RFC：Desktop 全局快捷键自定义与冲突回滚

- 状态：实施中
- 适用范围：`desktop/`
- 关联文档：[桌面端客户端架构](desktop-client-v0.zh-CN.md)、[超级 Quick Ask 与通知免打扰](desktop-super-quickask-presence-dnd.zh-CN.md)

## 1. 背景与目标

当前 `Looper.app` 的全局快速提问（Quick Ask）快捷键硬编码为 `Alt+Space`（macOS 显示为 `⌥Space`），并直接写死在主进程启动注册、应用菜单、系统托盘以及标题栏按钮中。在日常桌面工作流里，该热键容易与输入法切换、Spotlight 替代工具（如 Raycast / Alfred）或 IDE 快捷键冲突，且用户无法自定义或禁用。

本次设计的目标：

1. **持久化快捷键存储（`desktop/src/core/shortcut-store.ts`）**：沿用桌面端既有原子写盘模式持久化 `{ quickAskAccelerator, enabled }`，默认 `{ quickAskAccelerator: "Alt+Space", enabled: true }`；提供预置快捷键清单、Electron 加速器规范化与合法性校验、以及 macOS / Windows / Linux 展示格式化。
2. **热重注册与冲突自动回滚（`desktop/src/core/shortcut-manager.ts` + `desktop/src/main/main.ts`）**：以专用管理器替代硬编码注册；变更时先注销旧热键再注册新热键，一旦操作系统返回注册失败（冲突），立即检测冲突并干净回滚至上一个可用热键，返回结构化错误而非崩溃或静默失效。
3. **动态徽章与轻量配置浮层（`desktop/src/preload/preload-shell.ts`、`desktop/src/shell/shell.html`、`desktop/src/shell/shortcuts.html`）**：标题栏 Quick Ask 按钮按当前配置与操作系统实时渲染快捷键徽章（禁用时隐藏/弱化），并提供就近可访问的轻量设置浮层支持预设切换、按键录制/自定义输入、禁用与恢复默认，以及清晰的中英文冲突反馈。
4. **应用菜单与托盘联动**：快捷键变更后同步刷新应用菜单与菜单栏托盘上的快捷键提示，保持全局一致。

## 2. 方案对比与关键取舍

### 2.1 设置入口形态：标题栏内 DOM 下拉 vs 锚定轻量浮层窗口

| 维度 | 方案 A：在 `shell.html` 内渲染 DOM 下拉层 | 方案 B（推荐）：锚定于 Quick Ask 按钮下方的轻量 `BrowserWindow` 浮层 (`shortcuts.html`) |
| --- | --- | --- |
| 实现复杂度 | 需动态改大 `chromeView` 高度并处理与 `workspaceView` 的透明遮挡与点击穿透 | 复用现有 `quickAskWindow` / `pairWindow` 同款 `BrowserWindow` + `PRELOAD_SHELL` 模式，独立边界、无裁切 |
| 视觉与稳定性 | `chromeView` 固定高度为 `36px`，跨平台 `WebContentsView` 透明叠加存在命中与层级风险 | 精确锚定在标题栏按钮下方并按屏幕 `workArea` 钳位，`blur` / `Esc` 自动收起，支持浅/深主题与中英文 |
| 故障半径 | 异常时可能遮挡整个工作区点击 | 独立窗口，关闭或销毁不影响主工作区 |

**推荐方案 B**：在标题栏 Quick Ask 按钮旁提供紧凑下拉触发按钮（同时支持右键 Quick Ask 按钮、点击顶部 `⋯` 菜单或应用菜单打开），打开锚定浮层 `shortcuts.html`。

### 2.2 预设 `CommandOrControl+Shift+L` 与既有主窗口切换快捷键的协调

主进程既有逻辑将 `CommandOrControl+Shift+L` 注册为 `toggleMainWindow`（显示/隐藏主工作台）。若用户为 Quick Ask 选用 `CommandOrControl+Shift+L` 预设：

- **直接冲突拒绝**会导致官方预设始终不可用；
- **协调让位（推荐）**：当 Quick Ask 目标快捷键与 `toggleMainWindow` 默认键相同时，管理器先临时释放 `toggleMainWindow` 的该键绑定再为 Quick Ask 注册；若 OS 仍拒绝注册，回滚 Quick Ask 原热键的同时恢复 `toggleMainWindow` 绑定；后续用户将 Quick Ask 切回其他热键或禁用时，自动重新恢复 `toggleMainWindow` 的 `CommandOrControl+Shift+L`。

## 3. 核心架构与设计

```text
Shell Topbar (shell.html) / Shortcuts Popover (shortcuts.html)
  └── window.looperShell (preload-shell.ts, sandbox: true)
        ├── invoke("shortcuts:get")
        ├── invoke("shortcuts:set", { accelerator?, enabled })
        ├── invoke("shortcuts:reset")
        ├── invoke("shortcuts:open-popover", { anchorX, anchorY })
        ├── invoke("shortcuts:close-popover")
        └── on("shortcuts:changed", callback)
              │
              ▼ (IPC + sender 校验)
Main Process (main.ts)
  └── GlobalShortcutManager (core/shortcut-manager.ts)
        ├── ShortcutStore (core/shortcut-store.ts, userData/shortcuts.json)
        │     ├── SHORTCUT_PRESETS (4 个规范化预设)
        │     ├── validateAccelerator / normalizeAccelerator
        │     └── formatAcceleratorForDisplay / formatAcceleratorReadable
        ├── Electron globalShortcut 适配器（先 unregister 旧键，再 register 新键，失败回滚）
        └── 变更广播：shortcuts:changed + broadcastShellState + setupApplicationMenu + updateTrayMenu
```

### 3.1 持久化配置与工具（`desktop/src/core/shortcut-store.ts`）

- 落盘路径：`path.join(app.getPath("userData"), "shortcuts.json")`（无头/冒烟模式下写入系统临时目录，不污染用户目录）。
- 写入策略：目录 `0o700`、临时文件 `0o600` + `fs.renameSync` 原子替换。
- 数据结构：

```ts
export interface ShortcutConfig {
  quickAskAccelerator: string | null;
  enabled: boolean;
}
```

- 默认值：`{ quickAskAccelerator: "Alt+Space", enabled: true }`。
- 预置快捷键清单（`SHORTCUT_PRESETS`）：
  1. `Alt+Space`（macOS: `⌥Space`，Windows/Linux: `Alt+Space`，默认）
  2. `CommandOrControl+Shift+L`（macOS: `⌘⇧L`，Windows/Linux: `Ctrl+Shift+L`）
  3. `CommandOrControl+Shift+Space`（macOS: `⌘⇧Space`，Windows/Linux: `Ctrl+Shift+Space`）
  4. `Alt+Shift+Space`（由 `Option+Shift+Space` 规范化，macOS: `⌥⇧Space`，Windows/Linux: `Alt+Shift+Space`）
- 规范化与校验规则：
  - 将修饰键别名规范化并按固定顺序重排（`CommandOrControl` > `Command` > `Control` > `Alt` > `AltGr` > `Shift` > `Super`），例如 `Option+Shift+Space` → `Alt+Shift+Space`、`CmdOrCtrl+shift+l` → `CommandOrControl+Shift+L`；
  - 全局快捷键必须包含至少一个主修饰键（`CommandOrControl`/`Command`/`Control`/`Alt`/`AltGr`/`Super`）及恰好一个主键（允许 `Shift+F1..F24`，拒绝裸键如 `Space`/`A` 或仅 `Shift+字母` 以避免劫持正常打字）；
  - 拒绝空串、仅有修饰键、多个主键或非法 token。

### 3.2 热重注册与回滚状态机（`desktop/src/core/shortcut-manager.ts`）

- `initialize()`：读取持久化配置并尝试注册；若启动时即遇 OS 冲突，不崩溃，标记 `registered: false` 与 `startupConflict: true`，标题栏显示冲突提示供用户一键重选。
- `setQuickAskShortcut({ accelerator, enabled })`：
  - **禁用（`enabled: false`）**：注销当前已注册热键，保留原 `quickAskAccelerator`（若未显式传 `null`）以便再次启用时还原，保存磁盘，必要时恢复工作台默认键，广播变更。
  - **启用/修改（`enabled: true`）**：
    1. 校验并规范化新快捷键；非法时直接返回 `{ ok: false, invalid: true, error, errorZh, errorEn, state }`，不触碰现有注册与磁盘配置。
    2. 若与当前已注册热键一致且已启用，直接幂等返回 `{ ok: true, state }`。
    3. 按需暂让工作台键 → 注销旧热键 → 调用 `globalShortcut.register(next, onQuickAsk)`。
    4. 注册成功：持久化新配置，必要时恢复工作台键，广播变更并返回 `{ ok: true, state }`。
    5. 注册失败（返回 `false` 或抛错）：恢复工作台键（若曾让位）并重新注册旧热键完成回滚，保持原持久化配置不变，返回 `{ ok: false, conflict: true, rolledBack, error, errorZh, errorEn, state }`。
- `resetQuickAskShortcut()`：重置为 `{ accelerator: "Alt+Space", enabled: true }`（走同一热重注册与冲突回滚流程）。

### 3.3 IPC 契约与安全边界

- `shortcuts:get` → `ShortcutStateSnapshot`
- `shortcuts:set`（入参 `{ accelerator?: string | null; enabled: boolean }`）→ `ShortcutUpdateResult`
- `shortcuts:reset` → `ShortcutUpdateResult`
- `shortcuts:open-popover` / `shortcuts:close-popover` → 控制锚定浮层
- 主进程事件广播：`shortcuts:changed`（推送 `ShortcutStateSnapshot` 至所有 shell 视图与浮层），并同步更新 `looper-shell:state` 中的 `shortcuts` 字段。
- 所有 `shortcuts:*` IPC 均校验 `event.sender` 必须属于受信任的本地 Shell 视图（`chromeView` / `shortcutsWindow` / `quickAskWindow` / `pairWindow`），拒绝远程工作区页面调用。

## 4. 边界与异常兜底

- **损坏或缺失的配置文件**：`loadShortcutConfig` 自动回退默认值，不阻断应用启动。
- **启动时快捷键被系统占用**：保留应用可用性（标题栏点击与菜单入口始终可用），通过状态字段提示冲突，不弹阻塞式报错框。
- **回滚时旧键也被抢占**：极少数竞态下若旧键重注册同样返回 `false`，安全置空 `registeredAccelerator` 并标注 `rolledBack: false`，避免状态漂移。
- **无头 / 冒烟测试模式**：配置读写隔离至临时目录且跳过真实 OS 热键注册。
- **应用退出清理**：`before-quit` 中统一执行 `shortcutManager.dispose()` 与 `globalShortcut.unregisterAll()`。

## 5. 验证计划

1. **单元测试（Vitest）**：
   - `desktop/src/core/shortcut-store.test.ts`：默认加载、原子持久化、损坏文件容错、预设清单、`Option+Shift+Space` 等别名规范化、非法输入拒绝、macOS / Windows / Linux 徽章格式化。
   - `desktop/src/core/shortcut-manager.test.ts`：初始化注册、启动冲突容错、热重注册顺序（先注销旧键再注册新键）、OS 冲突检测与完整回滚（含不污染磁盘）、禁用/重启用记忆原键、恢复默认、`CommandOrControl+Shift+L` 与主窗口热键让位及恢复。
   - `desktop/src/core/tray-controller.test.ts`：补充自定义/禁用 Quick Ask 快捷键在托盘菜单中的动态呈现测试。
2. **构建与类型检查**：执行 `npm --prefix desktop test` 与 `npm --prefix desktop run build` 全量通过。
