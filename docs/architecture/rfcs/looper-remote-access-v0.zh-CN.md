# RFC：Looper 多模式接入架构设计——直连优先与可选轻量 Relay（PRD & ERD，v0）

- **状态：** 待确认（ERD 修订版：确立“直连是一等公民、Relay 节点严格可选”的统一接入架构，确认后进入 Phase A1 / A2 编码）
- **相关：**
  - [Looper 移动端架构与 iOS 原生应用 RFC](mobile-ios-v0.zh-CN.md)（`looper_dev_` 设备鉴权、多实例配对与子域名约定 M-D11）
  - [操作者 API 认证 RFC](operator-api-auth-v0.zh-CN.md)（`operator-token` 本机限定与 `PROXY_HEADERS` 边界）
  - [总体架构文档](../agent-system.md)（HTTP API 与部署入口）

---

## 1. 背景与设计原则

### 1.1 背景与核心诉求
`looper serve` 默认监听本机回环地址 `127.0.0.1:8767`，而 iOS 客户端（以及未来 Android / 远程浏览器）面临多样化的真实网络拓扑：
1. **同局域网 / 私有网络直连（无需任何中转服务器或域名）**：家里 Wi-Fi、办公室同网段、或已有 Tailscale / WireGuard 组网，手机直接连 Mac / Linux 宿主机，延迟最低（~2 ms）、零第三方依赖；
2. **自有公网 IP / 自有反代直连（无需 Relay）**：宿主机本身就在云服务器或已有公网 IP + Caddy/Nginx，手机直接连 `https://my-looper.example.com`；
3. **无公网 IP 的 5G 外网穿透（可选 Relay，零 `cloudflared`）**：宿主机在公司/家庭 NAT 后，既不想每台 Mac 安装 `cloudflared`，也不想占 iOS 唯一 VPN 槽位，希望用自建轻量中转 + 单主域泛子域名（`https://<slug>.<domain>`）随时随地访问；
4. **混合场景（同网直连、出门自动切中转）**：同一台 Looper 实例在家里/公司时直连宿主机，切 5G 出门后自动故障转移到公网/Relay 端点，无需手动切服、不丢失会话与 SSE 增量进度。

当前代码存在两个关键缺口：
- **直连缺口**：`looper/agents/mobile_auth.py` 的 `is_mobile_transport_allowed` 目前硬编码拒绝所有非 loopback 直连（即使在局域网或开启直接 TLS 也会返回 `403 https_required`），且 `looper serve` 尚不支持原生 TLS 或局域网 Bonjour `_looper._tcp` 广播；
- **可选穿透缺口**：尚无内置反向隧道客户端与轻量自建 Relay 服务端。

### 1.2 核心架构原则（RA-D1 – RA-D6）

| # | 原则 | 说明 |
| --- | --- | --- |
| **RA-D1** | **直连是一等公民，Relay 严格可选** | 不部署任何 Relay 节点、`relay.enabled = false`（默认）时，iOS 客户端即可通过局域网直连、VPN 直连、或自有公网 HTTPS 完整使用全部功能 |
| **RA-D2** | **默认零明文公网暴露，私网直连安全可选** | 公网访问一律强制 HTTPS（直连 TLS / 反代 HTTPS / Relay HTTPS）；局域网 / 私网直连优先支持**宿主机自动自签 TLS + 二维码证书指纹 Pin**，同时提供严格限定私网段的显式开关 `allow_private_lan_http`（绝不对公网 IP 放行明文 HTTP） |
| **RA-D3** | **单实例多端点、直连优先自动故障转移** | 一个已配对的 Looper 实例在 iOS 端可保存多个有序端点（如 `[LAN 直连, 公网/Relay]`），共享同一 `device_id`、`looper_dev_` Token 与 SSE `Last-Event-ID`；客户端优先探活直连，不通时快速回退备用端点，切回 Wi-Fi 后自动切回直连 |
| **RA-D4** | **宿主机零额外二进制依赖** | 无论直连还是启用 Relay，宿主机仅需运行 `looper serve`，不要求安装 `cloudflared`、`frpc` 或 VPN 客户端 |
| **RA-D5** | **100% 沿用既有鉴权隔离边界** | `operator-token` 继续严格限定宿主机本机回环直连；任何来自局域网、直连 TLS 或 Relay 的远程请求只能使用已配对 `looper_dev_` 设备 Token 或浏览器密码 Session |
| **RA-D6** | **Relay 零新增依赖且线协议语言无关** | 可选的 `looper relay serve` 内置于 `looper/relay/`（复用已有 `websockets`、`h11`、`httpx`），并定义语言无关的 `looper-relay/v1` 多路复用协议，未来需要万级并发时可无痛替换为 Go 服务端 |

---

## 2. 四种接入模式对比与全景拓扑

### 2.1 四种模式一览

| 模式 | 需要 Relay？ | 需要域名？ | 适用场景 | 传输安全 | 典型 URL |
| --- | --- | --- | --- | --- | --- |
| **模式 1：本机回环直连** | 否 | 否 | 本机开发、iOS Simulator | 本机 loopback | `http://127.0.0.1:8767` |
| **模式 2：局域网 / 私网直连** | **否** | **否** | 同 Wi-Fi、公司内网、Tailscale/WireGuard 组网 | **2A（推荐）**：原生自签 TLS + QR 证书指纹 Pin<br>**2B（可选）**：私网段明文 HTTP（显式开启，仅限 RFC1918/CGNAT/ULA） | `https://192.168.1.50:8767`<br>`http://my-mac.local:8767` |
| **模式 3：公网直连 HTTPS** | **否** | 是（自有） | 宿主机有公网 IP / 云主机 / 自配 Caddy/Nginx / Tailscale Serve | 标准公网 HTTPS（CA 证书） | `https://looper.example.com` |
| **模式 4：可选自建 Relay 中转** | **是（可选）** | 是（单主域） | 宿主机在 NAT 后、5G 外网免 VPN 访问、单域名多用户/多实例 | 公网 Caddy 通配符 TLS + 宿主机出站 WSS | `https://<slug>.example.com` |

> **混合推荐用法（直连 + 可选 Relay 双端点）**：宿主机同时启用局域网直连和可选 Relay；一次扫码写入主备两个端点。在同 Wi-Fi 下走直连（2 ms 延迟、零 VPS 流量、VPS 宕机也可用）；出门切 5G 自动无感切到 Relay。

### 2.2 总体架构图

```mermaid
flowchart TB
    subgraph IOS["iOS 原生客户端 (LooperApp + LooperKit)"]
        CM["ConnectionManager (直连优先 · 多端点探活与故障转移)\nEndpoints: [1. Direct LAN/VPN, 2. Public Direct / Optional Relay]\nNWPathMonitor 感知 Wi-Fi/5G 切换"]
        PIN["TLS Trust Delegate\n标准 CA 校验 + 可选局域网证书 SHA-256 Pin"]
        BNJ["BonjourDiscovery (_looper._tcp 局域网自动发现)"]
        CM --- PIN
        CM --- BNJ
    end

    subgraph DIRECT_NET["直连路径 (无需 Relay 节点)"]
        LAN["局域网 Wi-Fi / 私网 VPN\n(原生 TLS + Pin 或 显式私网 HTTP)"]
        PUB["自有公网 HTTPS\n(Caddy/Nginx 或直连 TLS 证书)"]
    end

    subgraph RELAY_OPT["可选路径：零配置 Docker Relay (VPS, 默认关闭)"]
        CADDY["官方 stock caddy:2-alpine (443/80)\nOn-Demand TLS 自动按需签发 HTTPS\n免 DNS API Key / 免自编译插件"]
        RELAY["looper relay serve (127.0.0.1:8080)\n/_relay/tls-allow (仅放行已注册 slug)\nPOST /v1/enroll (一次性自助注册)\nControl: relay.<domain>/v1/tunnel\nData: <slug>.<domain>/*"]
        VOL[("Docker Volume /data\nrelay-state.json (slug -> token_sha256)")]
        CADDY -- "TLS 准入查询 / Loopback 转发" --> RELAY
        RELAY --- VOL
    end

    subgraph HOST["宿主机：looper serve"]
        HTTP["HTTP / 原生 HTTPS 监听器\n(默认 127.0.0.1:8767，直连可配 0.0.0.0 / LAN IP)"]
        AUTH["鉴权与安全边界\noperator_auth (仅本机回环非代理)\nmobile_auth (回环 / 原生TLS / 显式私网 / 反代HTTPS)"]
        MDNS["可选 mDNS 广播 (_looper._tcp)"]
        RCLI["可选内置 RelayClient (默认关闭)\n出站 WSS 长连接 + 零缓冲 SSE 多路复用"]
        HTTP --> AUTH
        RCLI -- "Loopback HTTP/SSE\n+ X-Forwarded-Proto: https" --> HTTP
    end

    CM -- "优先直连 (模式 1/2)" --> LAN --> HTTP
    CM -- "公网直连 (模式 3)" --> PUB --> HTTP
    CM -. "NAT 穿透 / 5G 兜底 (模式 4, 可选)" .-> CADDY
    RCLI == "可选出站 WSS\nwss://relay.example.com/v1/tunnel" ==> CADDY
    MDNS -. "同 Wi-Fi 广播" .-> BNJ
```

---

## 3. 核心设计 A：直连接入能力（零 Relay 闭环）

### 3.1 `looper serve` 直连监听与传输安全（`mobile_auth.py` + `http_server.py`）

扩展 `looper/agents/mobile_auth.py` 的 `is_mobile_transport_allowed`，按精确传输类型判定（不再一刀切拒绝非 loopback）：

| 请求来源 | 判定条件 | `looper_dev_` 移动设备 | `operator-token` |
| --- | --- | --- | --- |
| **本机回环直连** | `is_loopback(peer)` 且无 `PROXY_HEADERS` | **允许** | **允许** |
| **本地反代 / 内置 Relay** | `is_loopback(peer)` 且有 `PROXY_HEADERS` 且 `X-Forwarded-Proto == "https"` | **允许** | **拒绝**（`NOT_LOCAL`） |
| **原生 TLS 直连（LAN 或公网）** | 连接本身经 `ssl.SSLContext`（`is_tls=True`）建立 | **允许** | **拒绝**（非本机回环） |
| **局域网 / 私网明文直连** | `mobile.allow_private_lan_http == True` 且 `is_private_lan_ip(peer)`（仅限 `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `fc00::/7`, `fe80::/10`）且无 `PROXY_HEADERS` | **允许** | **拒绝**（`NOT_LOCAL`） |
| **公网明文 HTTP** | 其余任何非 TLS 公网请求或反代 `http` | **拒绝**（`403 https_required`） | **拒绝**（`NOT_LOCAL`） |

> **关键安全不变量**：`operator_auth.py` 的 `NOT_LOCAL` 边界**零放松**；无论直连 TLS 还是私网 HTTP，都只能用于已配对的 `looper_dev_`（或浏览器密码登录），绝不允许远端使用 `operator-token`。

### 3.2 宿主机原生 TLS 与零域名自签证书 Pin
为让局域网/私网直连同时具备**零域名 + 真加密（防 Wi-Fi 嗅探）**：
- `looper serve` 新增可选 TLS 配置：
  - **自带证书模式**：`--tls-cert <path> --tls-key <path>`（适合公网域名或内网 CA 证书，iOS 走系统标准 TLS 校验）；
  - **一键自签局域网 TLS 模式**：`--tls-self-signed`（或配置 `direct.tls_mode = "self_signed"`）：
    - 首次启动在 `~/.looper/tls/` 自动生成 `0600` ECDSA P-256 密钥与包含当前本机 LAN IP / `.local` SAN 的自签证书；
    - 计算公钥 SPKI（或叶证书）的 **SHA-256 指纹**（`cert_sha256`），随配对二维码与 `/api/v1/remote_access/status` 一并输出；
    - iOS 端 `LooperKit` 通过 `URLSessionDelegate` 校验服务器证书指纹与该 `ServerProfile` 在 Keychain 中绑定的 `pinnedCertSHA256` 严格一致后放行——无需把任何自签 CA 装进 iOS 系统信任库！

### 3.3 局域网自动发现（Bonjour `_looper._tcp`）
- 当宿主机绑定非 loopback 地址且开启 `direct.bonjour_enabled = true` 时，广播标准 mDNS 服务 `_looper._tcp`（macOS 可零依赖复用内置 `dns-sd -R` 子进程，Linux 可选 `avahi-publish` 或轻量 UDP responder，未安装时静默降级不影响启动），TXT 记录携带：
  - `scheme=https|http`、`version=<looper_version>`、`fp=<可选证书指纹前16位>`（绝不暴露 Token 或敏感信息）。
- 直接打通 iOS 端已实现的 `BonjourDiscovery.swift`：手机和 Mac 在同一 Wi-Fi 下，打开 App → `Servers → 发现附近 Looper` 即可点选配对，无需手输 IP。

### 3.4 多端点配对协议扩展（`looper://pair` v1.1 向后兼容）
扩展现有 `looper://pair` URI，**100% 向后兼容已有参数**：
```text
looper://pair?url=<primary_encoded>&code=<code>&name=<label>[&alt=<endpoint2>][&alt=<endpoint3>][&fp=<sha256_hex>]
```
- `url`：首选端点（若有直连公网/LAN 端点则优先填入，或按配置顺序）；
- `alt`（可重复 0..N 次）：备用端点（例如 `url` 为局域网直连 `https://192.168.1.50:8767`，`alt` 为可选 Relay `https://alice-mac.example.com`）；若未开启 Relay，仅下发直连端点；
- `fp`（可选）：宿主机自签 TLS 证书的 SHA-256 指纹（仅对对应自签直连端点生效，不影响标准 HTTPS 的 Relay 端点）。

### 3.5 iOS 客户端直连与多端点智能路由（`LooperKit`）
1. **放宽 `ServerProfile` URL 校验**：
   - 支持标准 `https://`（任意公网/私网地址，支持可选 `pinnedCertSHA256`）；
   - 支持 `http://` 用于 loopback（`127.0.0.1` / `localhost` / `[::1]`）及**私网直连地址**（RFC1918 / `100.64.0.0/10` / `.local`，需在 UI 明确标注「局域网明文」徽标；继续硬拒绝公网 `http://`）；
2. **直连优先探活与自动切换（`ConnectionManager`）**：
   - 每个 `ServerEndpoint` 携带类型标签 `kind: .directLAN | .directPublic | .relay`；
   - 建立连接或 `NWPathMonitor` 检测到 Wi-Fi / 蜂窝网络切换时：
     - Wi-Fi 环境下优先并行/快速探测 `.directLAN`（800 ms 超时）；通则立刻走直连，不通则无缝切到 `.directPublic` / `.relay`；
     - 蜂窝 5G 环境下跳过不可达局域网地址，直接连接 `.directPublic` 或 `.relay`，消除等待延迟；
   - 切换端点后保留当前 `device_id`、`looper_dev_` Token 与 `lastEventId`，自动重连 `/api/mobile/events` 无感补齐事件；
   - 端点管理 UI（`Servers` Tab）支持随时手工新增/编辑/排序/删除某个实例的直连与中转端点，也支持“纯直连配对（无 Relay）”。

---

## 4. 核心设计 B：可选轻量自建 Relay（`looper/relay/`）

> **定位**：Relay 是**完全可选**的增强传输层（默认 `relay.enabled = false`）。仅在用户需要“无公网 IP 宿主机 + 5G 外网免 VPN + 单域名多实例”时启用。

### 4.1 技术选型与模块划分
- **零新增依赖**：复用 `pyproject.toml` 已有的 `websockets>=15`、`h11>=0.16`、`httpx>=0.27`、`PyYAML`，与 `looper` 共用同一 wheel 和 `ghcr.io/foolzzz/looper` 多架构镜像。
- 模块结构：
  - `looper/relay/protocol.py`：`looper-relay/v1` 帧编解码（JSON 控制帧 + 6 字节头 Binary 数据帧，单帧 ≤ 64 KiB）、slug 校验、Hop-by-Hop 头清洗；
  - `looper/relay/server.py`：`looper relay serve` 服务端（控制面 `Host == relay.<domain>` `/v1/tunnel` + 数据面 `Host == <slug>.<domain>` 流式转发 + 单活连接 `generation` 接管 + `SIGHUP` 热重载 + 并发流/包体限流 + `/_relay/healthz`）；
  - `looper/relay/client.py`：`looper serve` 内置 `RelayClient`（出站 WSS + 抖动指数退避重连 + `httpx.AsyncClient.stream()` 零缓冲 loopback 转发 + 断连穿透取消）。

### 4.2 `looper-relay/v1` 隧道复用协议要点
- **认证与防抢注**：握手携带 `Authorization: Bearer looper_rly_<secret>` 与 `X-Looper-Relay-Slug: <slug>`；VPS 侧 `relay.yaml` 强制 `slug ↔ token_sha256` 一对一常量时间校验，禁止保留子域（`relay`/`www`/`api`/`admin`/`status`/`health`）。
- **流式零缓冲与背压**：
  - 控制帧（JSON）：`hello`、`req_head`、`req_end`、`res_head`、`res_end`、`stream_cancel`、`stream_window`；
  - 数据帧（Binary）：`[1B kind (0x01 req / 0x02 res)][1B flags (0x01 eos)][4B stream_id][payload]`；
  - 单隧道并发流上限默认 `64`、请求体上限 `32 MiB`、单流背压窗口 `512 KiB`；外部断开 SSE 立刻发 `stream_cancel` 回收宿主机 `Broadcaster` 订阅，防泄漏。
- **宿主机离线语义**：宿主机隧道未连接时，Relay 返回 `503 Service Unavailable` + `{"error": "tunnel_offline", "slug": "..."}`，iOS 端识别为离线状态并尝试切换直连/备用端点，**绝不误判为 401 而清空本地 Keychain Token**。
- **本机无 TLS 联调模式**：`looper relay serve --allow-insecure-http` 仅在监听 loopback（`127.0.0.1`）时允许开启，方便在本机直接起 **真实 `looper serve` + 真实 `looper relay serve` + iOS Simulator** 三端闭环测试（禁止对非 loopback 绑定开启此开关）。

### 4.3 零配置 Docker 一键部署设计（核心亮点）

为了让 Relay 节点真正做到**“1 个环境变量 + `docker compose up -d`，全程免编辑 YAML、免配 DNS API Key、免自定义编译镜像”**，引入两项关键机制：

#### 机制 1：Stock Caddy On-Demand TLS + `/_relay/tls-allow` 准入接口（免 DNS API Token）
- 使用官方原版 `caddy:2-alpine` 镜像（无需 `xcaddy` 编译 DNS 插件），配置 `on_demand_tls { ask http://relay:8080/_relay/tls-allow }`；
- 域名服务商处只需配 2 条普通 `A` 记录（`relay → VPS_IP`、`* → VPS_IP`），**兼容全球任意域名商（Cloudflare / Namecheap / Porkbun / 阿里云 / 腾讯云），完全不需要 DNS API Key**；
- 首次访问 `https://<slug>.<domain>` 时，Caddy 向本机内网查询 `GET http://relay:8080/_relay/tls-allow?domain=<slug>.<domain>`：
  - 若是 `relay.<domain>` 或已注册且 `enabled=true` 的 `<slug>.<domain>` → Relay 返回 `200 OK`，Caddy 2 秒内经 HTTP-01 自动签发并永久自动续期 Let's Encrypt 证书；
  - 若是未知子域名或扫描器随机探测 → Relay 返回 `403 Forbidden`，Caddy 直接拒绝 TLS 握手，**彻底杜绝 Let's Encrypt 证书配额被刷爆**。
- （注：若用户仍偏好单张通配符证书，也提供可选 DNS-01 Caddyfile 注释示例。）

#### 机制 2：零 YAML 自助注册（`POST /v1/enroll`）+ Docker Volume 持久化
- 容器启动时只需传一个环境变量 `RELAY_DOMAIN=looper.example.com`（不挂载任何 `relay.yaml` 即可启动）：
  ```bash
  RELAY_DOMAIN=looper.example.com docker compose up -d
  ```
- 首次启动若 `/data/relay-state.json` 不存在，`looper relay serve` 自动生成高熵 `join_secret`（`looper_join_<32B>`，也可通过 `RELAY_JOIN_SECRET` 环境变量自定义），持久化到 Docker Volume `/data/relay-state.json`（仅存哈希或 `0600` 文件），并在日志打印一行可直接复制的接入命令（也可随时用 `docker compose exec relay looper relay join-command` 查看）；
- 宿主机首次接入时执行一条命令（或在 Dashboard 粘贴）：
  ```bash
  loopercli remote-access relay-join wss://relay.example.com/v1/tunnel --slug alice-mac --join-secret <secret>
  ```
  1. 宿主机向 `POST https://relay.example.com/v1/enroll` 提交 `join_secret` + 目标 `slug`；
  2. Relay 校验 `join_secret`（带 IP 限流）并原子抢占 `slug`（若已被其他机器注册返回 `409 slug_taken`，严防子域名抢注）；
  3. Relay 签发该 `slug` 专属的 `looper_rly_<32B>` 令牌，将 `slug → sha256(token)` 原子写入 `/data/relay-state.json`，仅本次返回明文令牌；
  4. 宿主机将其以 `0600` 权限落盘至 `~/.looper/relay-token`，立即建立 WSS 隧道。此后新增多台 Mac 或邀请同伴接入，**VPS 端零文件编辑、零容器重启**！
- **静态 YAML 锁死模式（可选）**：当显式挂载 `--config /etc/looper-relay/relay.yaml` 时自动关闭动态 `/v1/enroll`，切换为纯静态声明式配置（支持 `SIGHUP` 热重载），满足严格 GitOps / 审计场景。
- **管理运维 CLI（容器内一行执行）**：
  - `looper relay list`：列出已注册 `slug`、在线状态与最近连接时间；
  - `looper relay revoke --slug <slug>`：立即吊销并踢下线指定宿主机（同步触发 `/_relay/tls-allow` 拒绝新证书签发）；
  - `looper relay rotate-join-secret`：轮换一次性注册口令（不影响已接入宿主机的 `looper_rly_` 隧道令牌）；
  - `looper relay token-create --slug <slug>`：静态模式下离线生成令牌与 SHA-256 摘要。

#### 最小 `deploy/relay/docker-compose.yml` 形态
```yaml
services:
  caddy:
    image: caddy:2-alpine
    restart: unless-stopped
    ports: ["80:80", "443:443"]
    environment:
      - RELAY_DOMAIN=${RELAY_DOMAIN:?set RELAY_DOMAIN, e.g. looper.example.com}
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
      - caddy_config:/config
    depends_on: [relay]

  relay:
    image: ghcr.io/foolzzz/looper:latest
    restart: unless-stopped
    command: ["looper", "relay", "serve", "--domain", "${RELAY_DOMAIN}", "--listen", "0.0.0.0:8080", "--data-dir", "/data"]
    environment:
      - RELAY_JOIN_SECRET=${RELAY_JOIN_SECRET:-}
    volumes:
      - relay_data:/data

volumes:
  caddy_data:
  caddy_config:
  relay_data:
```
> 后续可在多阶段 `Dockerfile` 中增加轻量 `looper-relay` target（仅含 Python + `websockets`/`h11`/`httpx`/`PyYAML`，镜像体积 < 80 MB，无浏览器/Agent 运行时），当前 v0 直接复用已发布的官方多架构镜像 `ghcr.io/foolzzz/looper:latest`，零额外发布链路。

---

## 5. 统一管理面接口（`/api/v1/remote_access/*` + `loopercli`）

将直连与可选 Relay 收口到统一管理接口（全部 `operator_only`）：
1. `remote_access.status`（`risk: read`）：返回当前实例全部可达端点清单与状态：
   - `direct`: `{listen_host, listen_port, tls_mode, cert_sha256, allow_private_lan_http, bonjour_enabled, advertised_urls: [...]}`
   - `relay`: `{enabled, state, url, slug, public_url, connected_since, active_streams, reconnect_count, last_error}`
   - `recommended_endpoints`: 自动按“直连优先 + 可选 Relay”排序后的端点列表（供 `mobile_devices.pair_create` 自动组装二维码）。
2. `remote_access.configure_direct`（`risk: write`）：配置 `allow_private_lan_http`、自定义直连公开 URL（如自有反代 `https://looper.example.com`）、Bonjour 开关。
3. `remote_access.configure_relay`（`risk: write`，`credential_write: true`）：启停可选 Relay、配置 `url`/`slug` 与写入 `0600` `~/.looper/relay-token`，立即热重连或断开，无需重启 `looper serve`。
4. `mobile_devices.pair_create` 联动升级：
   - 不传 `public_url` 时，自动从 `remote_access.status.recommended_endpoints` 生成包含直连与（若已连上）Relay 端点的多端点二维码；
   - 支持显式参数 `--mode direct | relay | both`（默认 `both`，未开 Relay 时自动仅生成直连二维码）。

---

## 6. 安全与对抗威胁矩阵

| 威胁场景 | 防御措施 |
| --- | --- |
| **局域网公共 Wi-Fi（咖啡馆）抓包嗅探** | 默认推荐 `tls_mode=self_signed` + 证书指纹 Pin；`allow_private_lan_http` 默认 `false`，仅在用户显式确认家庭/受信内网时开启，且代码硬门禁拒绝一切非私网 IP |
| **攻击者通过直连或 Relay 试探宿主机 `operator-token`** | `operator_auth.py` 仅接受 loopback 且无 `PROXY_HEADERS` 的直连；LAN 直连、原生 TLS 直连、Relay 转发全部触发 `NOT_LOCAL` 硬拒绝 |
| **自建 Relay 被子域名抢注、扫描探测或刷爆证书** | `POST /v1/enroll` 强校验 `join_secret`（限流）且原子占位防抢注（`409 slug_taken`）；`slug ↔ token_sha256` 严格绑定；`/_relay/tls-allow` 仅放行 `relay.<domain>` 与已注册 slug，杜绝 Let's Encrypt 证书刷爆；控制面绑定 `Host == relay.<domain>`；离线/未注册子域统一返回 `503` |
| **Relay 遭遇 Slowloris / 超大包 / SSE 泄漏** | 单隧道最大 64 并发流、32 MiB 包体上限、512 KiB 流背压窗口、外部断连立即穿透 `stream_cancel` |
| **宿主机直连 TLS 私钥或 Relay 令牌泄露** | 私钥与 `~/.looper/relay-token` 强制 `0600` 权限、绝不写日志、绝不经 status 接口回显；VPS 仅存 SHA-256 摘要并支持 `SIGHUP` 即时吊销 |

---

## 7. 可观测性与监控

- **宿主机边界日志**：`direct_tls_ready`（仅打印 `cert_sha256` 前缀）、`mobile_auth_rejected`（新增细分原因 `private_lan_http_disabled` / `public_plaintext_denied`）、`relay_client_state`（状态切换、重连次数、错误摘要）。
- **Relay 边界日志与探活**：`relay_tunnel_connected` / `relay_tunnel_disconnected` / `relay_tunnel_auth_failed` / `relay_stream_closed`；`GET /_relay/healthz`（仅限 loopback 或 `control_host`）返回 `active_tunnels`、`active_streams`、`uptime_s`。
- **CLI 与健康自检**：`loopercli remote-access status` 一眼查看直连地址、证书指纹与可选 Relay 连通态；`loopercli system status` 在 Relay 鉴权失败或连续断连 > 2 min 时报 `warn`。

---

## 8. 分期实施与本机全链路验收计划

### Phase A1：直连一等公民闭环（零 Relay 即可用）
- **交付**：
  1. `mobile_auth.py` + `http_server.py`：支持原生 TLS（自有证书 + 自动自签证书与 SHA-256 指纹）及显式私网段 HTTP 开关（严格校验 RFC1918/CGNAT/ULA，公网明文继续 403）；
  2. 可选 Bonjour `_looper._tcp` 广播；
  3. `mobile_devices.pair_create` 支持多端点 `alt=` 与 `fp=` 载荷，以及 `remote_access.status` / `configure_direct`；
  4. iOS `LooperKit`：直连优先多端点探活（`ConnectionManager`）、自签证书 SHA-256 Pin 校验、私网 HTTP 允许与徽标、Bonjour 发现直连闭环。
- **验收**：单测 + 本机 `looper serve`（分别用 loopback、LAN 自签 TLS + Pin、LAN 私网 HTTP）与 iOS Simulator 直连配对、流式管家对话、Gate 审批全链路实测通过（**全程零 Relay**）。

### Phase A2：可选零配置 Docker Relay 与三端本机闭环
- **交付**：
  1. `looper/relay/`（`protocol.py`、`server.py`、`client.py`、`state.py`）+ `looper relay serve` / `enroll` / `list` / `revoke` / `rotate-join-secret` / `token-create`；
  2. 支持零配置 Docker Volume 模式（`/data/relay-state.json` + `POST /v1/enroll` 自助注册 + `/_relay/tls-allow` On-Demand TLS 准入）及可选静态 `--config relay.yaml` 模式；
  3. `looper serve` 内置可选 `RelayClient` + `remote_access.configure_relay` / `relay_join` + 二维码自动附带 Relay 备用端点；
  4. `deploy/relay/` 零配置 Docker Compose 模板（stock `caddy:2-alpine` On-Demand TLS + `ghcr.io/foolzzz/looper:latest`，单变量 `RELAY_DOMAIN` 一键起服）。
- **验收**：全量单测 + 本机三端联调（独立端口 `looper serve` + `looper relay serve` + iOS Simulator），验证：
  - **纯直连模式**（关闭 Relay）：正常配对与流式对话；
  - **纯 Relay 模式**（经 `looper relay serve` 转发）：正常配对、SSE 实时推流、断网重连补齐、`operator-token` 被拦截；
  - **混合双端点模式**：直连优先；断开直连自动故障转移到 Relay；Relay 宿主机离线返回 `503 tunnel_offline` 不清本地 Token。

### Phase A3：Web Dashboard 接入中心与 iOS 切网体验完善
- **交付**：
  1. Dashboard `Settings → Remote Access`（直连设置 + 可选 Relay 设置 + 二维码一键选择“直连 / Relay / 双端点”）；
  2. iOS `NWPathMonitor` 监听 Wi-Fi / 5G 切换自动切回直连，展示当前实际连接通路徽标（`LAN Direct` / `Direct HTTPS` / `Relay`）与 `503` 宿主机离线提示横幅。
