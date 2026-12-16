# RFC：Desktop 多窗口独立弹出注册表与 Web 触发器

- 状态：实施中
- 适用范围：`desktop/`、`web/`
- 关联文档：[产品设计与界面规范](../../design.md)、[桌面工作站架构](workstation-v3-attention-ui.zh-CN.md)

## 1. 背景与目标

在多任务并行处理场景下（例如一边在主工作台与数字员工对话，一边持续监控待确认门禁队列或对照实时 Web 预览调试），单窗口切换会打断上下文。既有桌面端虽提供了基础的“新建独立窗口”动作，但仍缺少统一的多窗口注册表、按业务键去重聚焦、按窗口维度持久化几何位置、同源 `popout=1` 拦截以及页面内一键弹出入口。

本次设计的目标：

1. **统一的独立窗口注册表（`PopoutRegistry`）**：按稳定业务键（如 `gates`、`task:<id>`、`preview:<id>`）追踪已打开的独立窗口，重复触发时自动恢复并前置已有窗口而非无限堆叠重复窗口。
2. **按键窗口位置持久化（`PopoutBoundsStore`）**：以 JSON 原子落盘各业务键的窗口位置与尺寸（LRU 上限 32 条），重新打开时按当前可用显示器 `workArea` 安全钳位，避免外接显示器断开后窗口落在屏幕外。
3. **零重登录共享会话与安全拦截**：所有独立窗口复用当前活跃服务器的 `persist:looper-<serverId>` 会话分区与 workspace preload；`setWindowOpenHandler` 仅拦截同源 `/?popout=1#...` 请求并交由原生窗口管理器打开，外链继续交由操作系统默认浏览器处理。
4. **通知聚焦抑制联动**：将 `PopoutRegistry` 中当前聚焦且可见的独立窗口路由汇总传入 `shouldSuppressForFocusedWindows`，用户在独立窗口查看门禁或任务时不再弹出重复 OS 通知。
5. **Web 端统一触发器与浏览器降级**：提供可复用的 `<PopoutButton />` 组件（在已处于 `?popout=1` 窗口内自动隐藏），在 Electron 中走 `window.looperDesktop.openPopout`，在普通浏览器中平滑降级到 `window.open(..., "noopener,width=1080,height=820")`，首期挂载至「待确认门禁」页头与「实时 Web 预览」工具栏。

## 2. 总体架构与核心设计

```text
Web Renderer (GatesPage / WorkLivePreview)
  └── <PopoutButton popoutKey routeHash title />
        ├── Electron: window.looperDesktop.openPopout({ key, routeHash, title })
        │     └── IPC: looper-desktop:open-popout (sender 校验)
        │           └── PopoutWindowManager
        │                 ├── normalizePopoutKey / buildPopoutUrl (同源与协议校验)
        │                 ├── PopoutRegistry (按键去重、聚焦/可见/路由状态追踪)
        │                 ├── PopoutBoundsStore (LRU 32 原子落盘 + workArea 钳位)
        │                 └── BrowserWindow (共享 persist:looper-<serverId> + hiddenInset)
        │                       └── setWindowOpenHandler -> isSameOriginPopoutUrl
        │                             ├── 命中同源 ?popout=1 -> 复用原生弹出管理器
        │                             └── 其他 http(s) 外链 -> shell.openExternal
        └── Browser Fallback: window.open("<pathname>?popout=1#<hash>", key, "noopener,width=1080,height=820")
```

### 2.1 键值规范化与 URL 安全边界（`desktop/src/core/popout-window-manager.ts`）

- **`normalizePopoutKey(raw: string): string`**：
  - 清洗如 `gates`、`task:<id>`、`preview:<id>` 的业务键，仅保留 `[A-Za-z0-9:._-]`，其余字符折叠为 `-`，去除首尾 `-`/`.`，截断至最大 80 字符；空结果回退为 `"default"`。保留大小写以避免区分大小写的任务 ID 碰撞。
- **`buildPopoutUrl(baseUrl: string, routeHash: string): string | null`**：
  - 校验 `baseUrl` 为合法 `http:` 或 `https:` URL；
  - 拒绝协议相对路径（`//...`）、非 `http:`/`https:` 协议（如 `javascript:`、`file:`）以及跨源完整 URL；
  - 规范化 `routeHash`（确保前导 `#`，缺省回退 `#work`），并写入查询参数 `popout=1`，返回完整同源 URL。
- **`isSameOriginPopoutUrl(targetUrl: string, serverOrigin: string): { routeHash: string; key: string } | null`**：
  - 仅在 `targetUrl` 与 `serverOrigin` 同源、协议为 `http:`/`https:` 且查询参数满足 `popout=1` 时命中；
  - 优先读取显式 `popoutKey` 查询参数，否则依据路由哈希推导稳定键（例如 `#work/view/gates` / `#gates` → `gates`，`#work/task/<id>` / `#tasks/<id>` → `task:<id>`）。

### 2.2 独立窗口注册表（`PopoutRegistry`）

维护当前打开的独立窗口元数据：

```ts
export interface PopoutEntry {
  windowId: number;
  key: string;
  routeHash: string;
  focused: boolean;
  visible: boolean;
}
```

核心能力：

- `register` / `unregisterByWindowId` / `unregisterByKey`：随窗口创建与 `closed` 事件同步维护 `key -> entry` 与 `windowId -> key` 双向索引。
- `findByKey(key)`：在打开请求进入时检查是否已存在活跃窗口；若存在且未销毁，恢复最小化状态、显示并聚焦窗口（若目标 `routeHash` 变化则同步更新页内哈希），返回 `{ ok: true, reused: true, windowId }`。
- `updateFocus` / `updateVisibility` / `updateRouteHash`：绑定 `focus`、`blur`、`show`、`hide` 与 `did-navigate-in-page` 事件，保证状态实时准确。
- `getFocusedHashes()` 与 `getFocusedWindows()`：输出所有 `focused && visible` 窗口的当前路由，直接喂入 `shouldSuppressForFocusedWindows`。

### 2.3 窗口几何状态持久化（`PopoutBoundsStore`）

- 落盘位置：`path.join(app.getPath("userData"), "popout-bounds.json")`（无头/冒烟模式下写入临时目录避免污染用户目录）。
- 写入方式：复用 `window-state.ts` 相同的安全策略——`0o700` 目录权限、临时文件 + `fs.renameSync` 原子替换、`0o600` 文件权限。
- 容量控制：按最近访问/更新顺序执行 **LRU 上限 32 条** 淘汰，防止历史任务键无限增长。
- 尺寸钳位：读取时调用 `clampWindowBounds(saved, displays, defaults)`，默认尺寸 `1080×820`、最小尺寸 `640×480`；首次打开无记录时按光标所在显示器居中并叠加级联偏移。

### 2.4 主进程与 Preload 桥接

- `desktop/src/preload/preload-workspace.ts` 在 `window.looperDesktop` 上暴露：
  - `openPopout(payload: { key: string; routeHash: string; title?: string }): Promise<{ ok: boolean; reused?: boolean; windowId?: number; error?: string }>`
  - 保留既有 `popOutWindow` 接口兼容旧调用方（如 `WorkSplitPane`），内部同样走注册表管理器以获得统一的边界持久化与通知抑制能力。
- `desktop/src/main/main.ts`：
  - 注册 `looper-desktop:open-popout` IPC 处理器，严格校验 `event.sender` 必须为当前活跃的 `workspaceView` 或已注册的独立窗口 `webContents`，拒绝未授权来源。
  - 新建轻量 `BrowserWindow` 时配置共享 `partition: persist:looper-${server.id}`、`preload: PRELOAD_WORKSPACE`、`contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`，macOS 使用 `titleBarStyle: "hiddenInset"`。
  - 在 `workspaceView` 与全部独立窗口上统一挂载 `setWindowOpenHandler`：命中 `isSameOriginPopoutUrl` 时转为调用原生弹出管理器并返回 `{ action: "deny" }`；其余 `http:`/`https:` 链接继续调用 `shell.openExternal`。
  - 窗口 `move`/`resize` 事件做 250ms 防抖保存，`close` 事件立即落盘，`closed` 事件清理定时器与注册表项。

### 2.5 通知聚焦抑制集成

`getFocusedLooperWindows()` 汇总：

1. 主窗口的可见/聚焦状态与 `workspaceView` 当前 URL；
2. `popoutRegistry.getFocusedWindows()` 返回的所有已聚焦且可见独立窗口及其当前 `routeHash`。

二者共同传入 `shouldSuppressForFocusedWindows`，确保无论用户正在主窗口还是独立窗口中浏览门禁/任务，均不会收到重复的系统横幅通知。

### 2.6 Web 端工具与 `<PopoutButton />`

- `web/src/lib/popout.ts`：
  - `isPopoutWindow(): boolean`：检测 `new URLSearchParams(window.location.search).get("popout") === "1"`。
  - `openPopoutWindow({ key, routeHash, title }): Promise<boolean>`：存在 `window.looperDesktop?.openPopout` 时调用原生 IPC，否则调用 `window.open(\`${window.location.pathname}?popout=1#${cleanHash}\`, key, "noopener,width=1080,height=820")`。
- `web/src/components/popout-button.tsx`：
  - 当 `isPopoutWindow()` 为 `true` 时返回 `null`，避免在独立窗口内套娃弹出；
  - 渲染紧凑双语图标按钮（`PictureInPicture2`，`title` 与 `aria-label` 为 `独立窗口打开` / `Open in pop-out window`）；
  - 挂载至：
    - `web/src/pages/gates.tsx` 页头：`popoutKey="gates"`、`routeHash="work/view/gates"`；
    - `web/src/components/work-live-preview.tsx` 工具栏：`popoutKey={\`preview:${taskId}\`}`、`routeHash={\`work/task/${encodeURIComponent(taskId)}\`}`。

## 3. 边界条件与异常兜底

| 场景 | 预期行为 |
|------|----------|
| 非法或跨源 `routeHash` / `baseUrl` | `buildPopoutUrl` 与 `isSameOriginPopoutUrl` 返回 `null`，IPC 返回 `{ ok: false, error }`，绝不加载外源页面到特权分区 |
| 重复点击同一 `key` 的弹出按钮 | 命中 `PopoutRegistry.findByKey`，恢复并前置既有窗口，返回 `{ ok: true, reused: true }` |
| 外接显示器断开后重开已记录窗口 | `clampWindowBounds` 自动将坐标与宽高钳位到当前最近可用显示器 `workArea` 内 |
| `popout-bounds.json` 损坏或磁盘不可写 | 读取忽略损坏条目并回退默认尺寸；写入异常在主进程安全捕获，不阻断窗口打开 |
| 已在 `?popout=1` 独立窗口内访问页面 | `isPopoutWindow()` 返回 `true`，`<PopoutButton />` 返回 `null` 不渲染 |
| 浏览器端 `window.open` 抛出异常或不可用 | `openPopoutWindow` 安全捕获并返回 `false`，不崩溃页面 |
| 非授权 `webContents` 调用 `looper-desktop:open-popout` | 主进程校验 `event.sender` 失败后直接拒绝 |

## 4. 验证与测试计划

1. **Desktop 单元测试（Vitest）**：`desktop/src/core/popout-window-manager.test.ts` 覆盖键值清洗与长度截断、URL 构造与跨源拒绝、同源 `popout=1` 识别与外链放行、`PopoutBoundsStore` 持久化/权限/LRU-32 淘汰/多屏钳位/损坏 JSON 恢复、`PopoutRegistry` 去重与聚焦路由输出、以及与 `shouldSuppressForFocusedWindows` 的集成验证。
2. **Web 单元测试（Vitest）**：`web/src/components/popout-button.test.tsx` 覆盖 `isPopoutWindow` 判断、`?popout=1` 时隐藏按钮、Electron `window.looperDesktop.openPopout` 调用、标准浏览器 `window.open` 降级参数与双语无障碍标签；同时复跑 `gates.test.tsx` 与 `work-split-preview.test.tsx` 确保零回归。
3. **构建校验**：分别通过 `desktop`（`npm test && npm run build`）与 `web`（`npx vitest run ... && npm run build`）。
