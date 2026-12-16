# iOS 设备 UDID 帮助页与获取助手（ERD）

## 1. 背景与目标

在向 Apple Developer Portal 注册测试真机（Development / Ad Hoc Provisioning）时，需要填写每台 iPhone / iPad 的 25 位（或早期 40 位）UDID。iOS 系统「设置 → 关于本机」默认隐藏 UDID，WebView / Safari JavaScript 也无法直接读取硬件标识。

本方案在 Looper 中新增两层互补能力，让开发者在任意网络条件下都能以最低成本获取 iOS 设备 UDID：

1. **免登录移动端独立帮助页（`GET /ios/udid`）**：
   - iPhone / iPad 扫码或直接访问即可打开，不触碰 Operator 登录态，不暴露任何任务、记忆或私有配置。
   - 支持 **Apple Over-the-Air Profile Delivery（`Profile Service` `.mobileconfig`）一键自动读取 UDID**，读取完成后由系统自动销毁临时描述文件并通过 `HTTP 301` 跳转回 Safari 展示与复制 UDID，同时自动回传给电脑端扫码会话。
   - 内置微信 / 飞书等内置 WebView 识别提醒（引导在 Safari 打开）、纯 HTTP 回调 ATS 风险提示、自签 TLS 证书信任辅助入口、Mac / Windows 数据线图文指引，以及 24 位 USB 序列号自动转 25 位标准 UDID 的校验与手动同步工具。
2. **电脑端 `Settings → Mobile Devices` 集成助手卡片（`IosUdidHelperCard`）**：
   - **无线扫码联动**：生成含短生命周期 `watch_id` 的 `/ios/udid?watch=<watch_id>` 二维码（支持自定义 HTTPS/隧道 Base URL，并在仅监听 `127.0.0.1` 时显式提示），轮询并自动接收手机回传的 UDID，一键复制 UDID 或 Apple Developer 批量导入行（`Device Name<TAB>UDID`）。
   - **Mac USB 数据线一键检测**：调用只读只限 macOS 的 `xcrun xctrace list devices`（及无 Xcode 时的 `system_profiler SPUSBDataType -json` 24→25 位序列号标准化兜底），无需网络或描述文件即可直接列出本机 USB 连接的 iPhone / iPad UDID。

## 2. 接口与路由设计

### 2.1 公开移动端路由（`Access.MOBILE`，不要求 Operator Cookie）

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/ios/udid` | `GET` | 响应式双语帮助页；可选 `?watch=<watch_id>` 与 `?result=<result_token>` 展示结果卡片 |
| `/ios/udid/app.js` | `GET` | 独立外部脚本（支持严格 `script-src 'self'` CSP，零内联脚本） |
| `/ios/udid/profile.mobileconfig` | `GET` | 下发一次性 `Profile Service` 描述文件（`application/x-apple-aspen-config`），仅申请 `UDID` / `PRODUCT` / `VERSION` |
| `/ios/udid/enroll` | `POST` | 接收 iOS `profiled` 提交的 PKCS#7 CMS 签名 plist，校验并消耗一次性 `nonce`，返回 **`301 Moved Permanently`** 至 `/ios/udid?result=<result_token>` |
| `/ios/udid/report` | `POST` | 手机页手动校验/标准化后将 UDID 同步至已打开的 `watch_id` 会话 |
| `/ios/udid/tls-cert.cer` | `GET` | 当服务开启 Native TLS（自签或自定义证书）时提供**仅公钥**证书下载（永不暴露私钥） |

### 2.2 Operator 私有 v1 API（`operator_only=True`，`ActionLevel.INSIDE`）

| Operation ID | 路径 | Risk | 说明 |
| --- | --- | --- | --- |
| `mobile_devices.udid_watch_create` | `POST /api/v1/mobile_devices/udid_watch_create` | `write` | 创建 15 分钟 `watch_id`，结合 `RemoteAccessController` 推导最佳可达 `/ios/udid` 地址与 `loopback_only` / `is_https` 状态 |
| `mobile_devices.udid_watch_poll` | `POST /api/v1/mobile_devices/udid_watch_poll` | `read` | 轮询指定 `watch_id` 是否已捕获到设备 UDID |
| `mobile_devices.ios_usb_detect` | `POST /api/v1/mobile_devices/ios_usb_detect` | `read` | 在 macOS 宿主上检测当前通过 USB 连接的 iOS 设备并标准化 UDID |

## 3. 安全边界与异常兜底

- **最小数据采集**：`.mobileconfig` `DeviceAttributes` 仅包含 `UDID`、`PRODUCT`、`VERSION`，严禁采集 `IMEI`、`ICCID`、`MEID`、`SERIAL` 等敏感硬件字段。
- **内存有界与无持久化**：`IosUdidRegistry` 仅在进程内存中保留最多 128 条 `watch` / `nonce` / `result` 记录（`nonce` 10 分钟一次性消耗，`watch` 与 `result` 15 分钟 TTL 自动淘汰），无数据库迁移风险，重启清空。
- **防滥用与防注入**：
  - `/ios/udid/profile.mobileconfig`、`/ios/udid/enroll`、`/ios/udid/report` 复用服务器 `PairingRateLimiter` 做按 IP 限流。
  - `/ios/udid/enroll` 强制请求体上限 64 KiB，提取 `<plist>...</plist>` 后拒绝包含 `<!ENTITY` 的输入，使用 Python 标准库 `plistlib.loads` 解析，并按严格正则校验 UDID（25 位 `XXXXXXXX-XXXXXXXXXXXXXXXX` 或 40 位十六进制）。
  - HTML 响应携带严格 CSP（`default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`）和 `Cache-Control: no-store`。
- **异步与超时规范**：USB 检测使用 `asyncio.create_subprocess_exec` 配合 `async with asyncio.timeout(4.0):`（禁用 `asyncio.wait_for`），非 macOS 平台安全返回 `supported: false, devices: []`，不阻塞事件循环。

## 4. 验收与验证

- 后端单测（`tests/test_ios_udid.py`）：覆盖 UDID 标准化（25 位、24→25 位 USB 序列号、40 位与非法输入）、无鉴权访问 `/ios/udid` 与严格 CSP、`.mobileconfig` 最小属性集、模拟 DER PKCS#7 二进制包裹 plist 触发 `301` 跳转与 `watch_id` 联动、一次性 `nonce` 防重放、XXE 拦截、手动回传、以及 `xctrace` / `SPUSBDataType` 解析。
- 策略与契约门禁：`test_client_policy.py`、`test_tool_levels.py`、`test_v1_domain_discovery.py`、`test_api_v1_document.py`、`test_task_drafts_db.py`、`test_mobile_devices_db.py`、`test_async_file_io_ratchet.py`、`test_asyncio_wait_for_ratchet.py`、`test_web_source_boundary.py`。
- 前端单测（`web/src/components/devices-settings.test.tsx`）：覆盖二维码生成、回环地址提示、轮询捕获展示与 USB 检测展示。
