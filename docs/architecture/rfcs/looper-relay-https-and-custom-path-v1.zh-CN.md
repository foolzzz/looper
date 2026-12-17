# Looper Relay v1.1：原生 WSS/HTTPS 双传输与自定义 Path / 单域名路由设计（ERD）

- 状态：实施中
- 关联文档：[looper-remote-access-v0.zh-CN.md](./looper-remote-access-v0.zh-CN.md)

## 1. 背景与目标

Looper Relay v1（`looper-relay/v1`）当前存在三类部署与协议约束：

1. **仅支持明文监听，依赖外置反代终止 TLS**：`looper relay serve` 的 `asyncio.start_server` 仅开启明文 TCP 监听，无法直接暴露 `https://` 与 `wss://`。
2. **隧道仅支持 WebSocket（`Upgrade: websocket`）**：在部分企业网关或 L7 反向代理后，API Token 场景的 WebSocket Upgrade 请求会被拦截或剥离，但标准长连接 `HTTPS`（SSE 流式下行 + `POST` 上行）可实时透传、零缓冲工作。
3. **路径写死且强制泛子域名路由**：
   - 服务端写死 `/v1/tunnel`、`/v1/enroll`、`/_relay/healthz`、`/_relay/tls-allow`，且数据面仅支持 `<slug>.<domain>` 泛子域名提取；
   - 客户端 `_build_enroll_url` 丢弃了自定义路径前缀；
   - 在共享单域名子路径（例如 `https://gateway.example.com/_apps/looper-relay/...`）或外层网关占用 `Authorization` 请求头的环境下，无法直接部署与鉴权。

### 目标

1. **原生 `WSS` 与 `HTTPS` 服务端终止**：`looper relay serve` 支持 `--tls-cert/--tls-key` 与 `--tls-self-signed` 原生 TLS 监听，同时保持兼容外置反代（`X-Forwarded-Proto: https`）。
2. **`WSS + HTTPS` 双传输层与自动回退**：
   - `RelayServer` 同时提供 WebSocket 隧道（`<tunnel_path>`）与纯 HTTP/HTTPS 长连接双工隧道（`GET <tunnel_path>/stream` SSE 下行 + `POST <tunnel_path>/send` 上行）；
   - `RelayClient` 支持 `transport: "auto" | "ws" | "https"`：默认 `"auto"` 优先尝试 `wss://`，遇到非鉴权型网关拦截/降级时自动无缝回退到 `https://` 长连接；配置 `"https"` 则跳过 WebSocket 探测直连纯 HTTPS。
3. **自定义 Path 前缀与单域名路径路由**：
   - 支持 `--base-path`（如 `/_apps/looper-relay`）、`--tunnel-path`、`--enroll-path` 与可选 `--default-slug`；
   - 支持单域名路径路由 `<base_path>/s/<slug>/*`（自动剥离前缀后将真实路径如 `/api/mobile/ping` 转发给宿主机 `looper serve`），同时 100% 保留既有 `<slug>.<domain>` 泛子域名模式。
4. **网关安全的独立鉴权头**：
   - Relay 隧道鉴权优先读取 `X-Looper-Relay-Token`，回退读取 `Authorization: Bearer <looper_rly_...>`；当 `RelayClient` 带有外层网关 `Authorization` 头时，不再覆盖外层网关鉴权头；
   - 宿主机移动端设备鉴权支持 `X-Looper-Device-Token: looper_dev_...` 与 `Authorization: Bearer looper_dev_...`，严格维持 `operator-token` 与 API Client token 的既有安全边界不变。

## 2. 协议与接口设计

### 2.1 自定义路径与单域名路由

`RelayServerConfig` 新增配置项：

| 参数 / CLI Flag / 环境变量 | 默认值 | 说明 |
|---|---|---|
| `base_path` / `--base-path` / `RELAY_BASE_PATH` | `""` | 自定义路径前缀（规范化为 `""` 或 `"/foo/bar"`，无尾斜杠，拒绝 `..` / `//` / 查询串） |
| `tunnel_path` / `--tunnel-path` | `<base_path>/v1/tunnel` | WebSocket 隧道入口；HTTP 长连接入口为 `<tunnel_path>/stream` 与 `<tunnel_path>/send` |
| `enroll_path` / `--enroll-path` | `<base_path>/v1/enroll` | 一次性自助注册接口 |
| `default_slug` / `--default-slug` / `RELAY_DEFAULT_SLUG` | `None` | 单实例部署时的默认路由 slug（命中 `<base_path>/*` 且未匹配控制面与 `/s/<slug>` 时生效） |
| `tls_cert` / `--tls-cert`, `tls_key` / `--tls-key` | `None` | 原生 TLS 证书与私钥路径（TLS 1.2+） |
| `tls_self_signed` / `--tls-self-signed` | `False` | 自动在数据目录生成并持久化 `0600` 自签名证书 |

控制面优先匹配顺序（在单域名模式下 `control_host` 允许等于 `domain`）：

1. `GET <base_path>/_relay/healthz`（回环地址同时接受 `/_relay/healthz` 便于容器探活）
2. `GET <base_path>/_relay/tls-allow`
3. `POST <enroll_path>`：响应返回 `slug`、`token`、`public_url`、`tunnel_url`、`http_tunnel_url`
4. `GET <tunnel_path>`：`Upgrade: websocket` 进入 WebSocket 隧道；非 Upgrade 返回 `426 Upgrade Required`
5. `GET <tunnel_path>/stream`：HTTP/HTTPS 长连接下行 SSE 流
6. `POST <tunnel_path>/send`：HTTP/HTTPS 长连接上行帧投递

数据面路由顺序：

1. **路径前缀 `/s/<slug>`**：路径等于 `<base_path>/s/<slug>` 或以 `<base_path>/s/<slug>/` 开头时，提取 `<slug>` 并将转发目标路径剥离该前缀（保留 query string；空路径归一化为 `/`）。
2. **泛子域名 `<slug>.<domain>`**：沿用 v1 规则（若配置了 `base_path` 则剥离匹配前缀）。
3. **默认单实例 `--default-slug`**：当配置了 `default_slug` 且请求路径位于 `<base_path>` 下时，路由至 `default_slug` 并剥离 `base_path`。

### 2.2 HTTPS 长连接双工隧道线协议

与 WebSocket 复用完全一致的 `looper-relay/v1` 控制帧与流控语义，仅在传输封装层使用 NDJSON/SSE 信封：

- 控制帧信封：`{"f":"c","d":<control_frame_dict>}`
- 二进制数据帧信封：`{"f":"b","k":<kind_int>,"s":<stream_id>,"e":<eos_bool>,"p":"<base64_payload>"}`

通道交互流程：

1. **下行长连接 `GET <tunnel_path>/stream`**：
   - 请求头携带 `X-Looper-Relay-Slug: <slug>` 与 `X-Looper-Relay-Token: <looper_rly_...>`（无外层网关 `Authorization` 冲突时亦可携带 `Authorization: Bearer <looper_rly_...>`）。
   - 服务端鉴权通过后返回 `200 OK`、`Content-Type: text/event-stream`、`Cache-Control: no-cache, no-transform`、`X-Accel-Buffering: no`，立即推送 `data: {"f":"c","d":{"type":"hello",...}}\n\n`。
   - 后续所有下发给宿主机的 `req_head` / `req_body` / `req_end` / `stream_window` / `stream_cancel` 均以 `data: <envelope>\n\n` 实时刷写；空闲每 `http_keepalive_s`（默认 15s）发送 `: keepalive\n\n` 保活并探测断链。
   - 新一代隧道上线或 slug 被 revoke 时，旧一代 SSE 流立即终止并关闭连接。
2. **上行投递 `POST <tunnel_path>/send`**：
   - 请求头携带 `X-Looper-Relay-Slug`、`X-Looper-Relay-Token` 与 `X-Looper-Relay-Generation: <generation>`，`Content-Type: application/x-ndjson`。
   - 请求体包含 1 条或多条按 `\n` 分隔的信封（客户端自动批量合并队列中就绪帧，单批最多 64 帧 / 512 KiB，降低 HTTP 往返次数）。
   - 服务端校验 generation 匹配（不匹配返回 `409 generation_mismatch`），按序送入 `_ActiveTunnel` 的响应头/响应体/窗口/取消状态机，返回 `200 {"ok":true}`。

### 2.3 客户端与控制面配置

- `RelayClientConfig` 新增：
  - `transport: Literal["auto", "ws", "https"] = "auto"`（兼容别名 `"wss" -> "ws"`, `"http" -> "https"`）
  - `relay_verify: bool | ssl.SSLContext = True`
- `RemoteAccessController` 与 `/api/v1/remote_access/{configure_relay,relay_join}` 新增可选参数：
  - `transport`: `"auto" | "ws" | "https"`（持久化于 `remote-access.json`）
  - `extra_headers`: `dict[str, str]`（独立持久化于 `0600` 权限的 `<runtime_root>/relay-headers.json`，绝不写入 `remote-access.json`，绝不在 `status_snapshot()` 或日志中回显）
- 出站代理兼容：`enroll_remote` 与 `RelayClient` HTTP 隧道客户端对非回环目标启用 `trust_env=True`，对回环目标保持 `trust_env=False`。

## 3. 安全边界与异常兜底

1. **`operator-token` 隔离不变**：`X-Looper-Device-Token` 仅接受 `looper_dev_` 前缀的移动端设备令牌，严禁用于 `operator-token` 或 `lpc_` API Client 令牌；通过 Relay 到达的 `operator-token` 始终返回 `401`。
2. **防凭证泄漏**：`sanitize_request_headers` 强制剥离 `X-Looper-Relay-Token` 与 `X-Looper-Relay-Generation`，不向上游透传；`relay-token` 与 `relay-headers.json` 均采用 `0600` 原子写入。
3. **自动回退与断线自愈**：
   - `transport="auto"` 仅在 WebSocket 握手被网关拒绝/降级（`InvalidStatus` 且状态码非 `401/403/429/503`，或 `InvalidHandshake`）时切入 HTTPS 长连接；遇到 `401/403` 立即进入 `auth_failed` 长退避，不盲目重连。
   - SSE 流断链或上行收到 `409 generation_mismatch` 时，自动清理残留流并按指数退避重建隧道。

## 4. 验收标准

- 单测与端到端测试覆盖：
  - 原生自签名 TLS 的 `RelayServer` 直连 `https://` enroll + `wss://` / `https://` 隧道；
  - 纯 `HTTPS` 长连接端到端转发 JSON 请求、分块上传与实时 SSE 流（无缓冲延迟）、流控窗口、取消与 revoke；
  - 模拟外层代理拦截 `Upgrade: websocket` 返回 `200 HTML` / `426` 时，`transport="auto"` 自动回退至 `HTTPS` 长连接并成功转发请求；
  - `--base-path` + `/s/<slug>/*` + `--default-slug` + `_build_enroll_url` 自定义前缀保留；
  - 外层 `Authorization` 与 `X-Looper-Relay-Token` / `X-Looper-Device-Token` 共存，且 `X-Looper-Device-Token` 携带 `operator-token` 被严格拒绝 `401`。
