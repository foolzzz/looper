import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 4: Multi-instance switcher, 5 pairing/connection modes (QR, Deep Link / Paste,
/// Bonjour LAN Discovery, Direct Token, Multi-Endpoint Failover), health summary, Face ID lock, and sign-out.
struct ServersView: View {
    @Bindable var store: LooperStore
    @Binding var faceIDLockEnabled: Bool

    @State private var isShowingScanner: Bool = false
    @State private var isShowingManualPair: Bool = false
    @State private var isConfirmingDisconnect: Bool = false
    @State private var pairingError: String?
    @State private var isPairing: Bool = false
    @State private var isSendingTestPush: Bool = false
    @State private var isProbingDirect: Bool = false
    @State private var newEndpointURLText: String = ""
    @State private var newEndpointKindSelection: EndpointKindSelection = .auto
    @State private var newEndpointPinText: String = ""

    var body: some View {
        NavigationStack {
            List {
                Section(store.tx("已配对实例", "Connected Instances")) {
                    if store.servers.isEmpty {
                        Text(store.tx("尚未配对任何 Looper 实例。", "No Looper instances paired yet."))
                            .foregroundStyle(.secondary)
                    } else {
                        ForEach(store.servers) { server in
                            Button {
                                LooperHaptics.impactLight()
                                Task { await store.selectServer(server.id) }
                            } label: {
                                HStack(spacing: 12) {
                                    Image(systemName: store.activeServerId == server.id ? "checkmark.circle.fill" : "circle")
                                        .foregroundStyle(store.activeServerId == server.id ? LooperTheme.accent : .secondary)

                                    VStack(alignment: .leading, spacing: 3) {
                                        HStack(spacing: 6) {
                                            Text(server.name)
                                                .font(.headline)
                                                .foregroundStyle(.primary)
                                            StatusPill(
                                                server.scope == .full
                                                    ? store.tx("读写", "Full")
                                                    : store.tx("只读", "Read Only"),
                                                color: server.scope == .full ? LooperTheme.success : LooperTheme.warning
                                            )
                                            if store.activeServerId == server.id {
                                                TransportBadge(
                                                    label: store.activeTransportLabel,
                                                    isPlaintextLAN: store.isUsingPlaintextLAN,
                                                    isOffline: store.connectionState.isHostOffline
                                                )
                                            } else if let primary = server.endpoints.first {
                                                TransportBadge(
                                                    label: primary.transportLabel,
                                                    isPlaintextLAN: primary.isPlaintextLAN
                                                )
                                            }
                                        }
                                        Text(
                                            store.activeServerId == server.id
                                                ? (store.activeEndpointURL?.absoluteString ?? server.baseURL.absoluteString)
                                                : server.baseURL.absoluteString
                                        )
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                            .lineLimit(1)
                                        if server.endpoints.count > 1 {
                                            Text(
                                                store.tx(
                                                    "已配置 \(server.endpoints.count) 个端点",
                                                    "\(server.endpoints.count) endpoints configured"
                                                )
                                            )
                                                .font(.caption2)
                                                .foregroundStyle(.secondary)
                                        }
                                        Text("\(store.tx("设备", "Device")): \(server.deviceId)")
                                            .font(.caption2.monospaced())
                                            .foregroundStyle(.secondary)
                                    }
                                    Spacer()
                                }
                            }
                        }
                    }

                    Button {
                        isShowingScanner = true
                    } label: {
                        Label(store.tx("扫描配对二维码", "Scan Pairing QR Code"), systemImage: "qrcode.viewfinder")
                    }
                    .disabled(isPairing)

                    Button {
                        pastePairingPayloadFromClipboard()
                    } label: {
                        Label(store.tx("粘贴配对链接或 JSON", "Paste Pairing Link or JSON"), systemImage: "doc.on.clipboard")
                    }
                    .disabled(isPairing)

                    Button {
                        isShowingManualPair = true
                    } label: {
                        Label(store.tx("附近设备 / 手动 / 直连令牌", "Nearby / Manual / Direct Token"), systemImage: "network")
                    }
                    .disabled(isPairing)
                }

                if let active = store.activeServer {
                    Section(store.tx("当前实例状态", "Active Instance Health")) {
                        LabeledContent(store.tx("状态", "Status")) {
                            StatusPill(connectionBadgeText, color: connectionBadgeColor)
                        }
                        LabeledContent(store.tx("传输链路", "Transport")) {
                            HStack(spacing: 6) {
                                TransportBadge(
                                    label: store.activeTransportLabel,
                                    isPlaintextLAN: store.isUsingPlaintextLAN,
                                    isOffline: store.connectionState.isHostOffline
                                )
                                Text(store.currentNetworkInterface.displayName)
                                    .font(.caption2)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        LabeledContent(store.tx("切换策略", "Hysteresis")) {
                            Text(store.hysteresisStatusSummary)
                                .font(.caption)
                                .foregroundStyle(store.activeEndpointMode == .relay ? LooperTheme.warning : LooperTheme.success)
                        }
                        if store.connectionState == .connected && store.activeEndpointMode == .relay {
                            Button {
                                isProbingDirect = true
                                LooperHaptics.impactLight()
                                Task {
                                    _ = await store.probeDirectForPromotionNow()
                                    isProbingDirect = false
                                }
                            } label: {
                                HStack {
                                    Label(store.tx("立即探测直连", "Probe Direct LAN"), systemImage: "antenna.radiowaves.left.and.right")
                                    Spacer()
                                    if isProbingDirect {
                                        ProgressView().controlSize(.small)
                                    }
                                }
                            }
                            .disabled(isProbingDirect)
                        }
                        if store.isUsingPlaintextLAN {
                            Label(
                                store.tx(
                                    "当前为局域网明文 HTTP（无 TLS），建议仅在受信任的家庭或 VPN 网络使用。",
                                    "Plaintext private LAN HTTP (no TLS). Recommended only on trusted home/VPN networks."
                                ),
                                systemImage: "exclamationmark.shield.fill"
                            )
                            .font(.caption2)
                            .foregroundStyle(LooperTheme.warning)
                        }
                        if let fpPrefix = store.activePinnedFingerprintPrefix {
                            LabeledContent(store.tx("TLS 证书指纹", "TLS Cert Pin")) {
                                Label("sha256:\(fpPrefix)…", systemImage: "checkmark.shield.fill")
                                    .font(.caption.monospaced())
                                    .foregroundStyle(LooperTheme.success)
                            }
                        }
                        if let activeEndpoint = store.activeEndpointURL {
                            LabeledContent(
                                store.isUsingFallbackEndpoint
                                    ? store.tx("当前端点（回退）", "Active (Fallback)")
                                    : store.tx("当前端点", "Active Endpoint")
                            ) {
                                Text(activeEndpoint.host ?? activeEndpoint.absoluteString)
                                    .font(.caption.monospaced())
                                    .foregroundStyle(store.isUsingFallbackEndpoint ? LooperTheme.warning : .secondary)
                            }
                        }
                        if case .hostOffline = store.connectionState {
                            Button {
                                Task {
                                    await store.refreshBootstrap()
                                    if store.connectionState == .connected {
                                        store.startEventStream()
                                    }
                                }
                            } label: {
                                Label(store.tx("重试连接", "Retry Connection"), systemImage: "arrow.clockwise")
                            }
                        }
                        let resolvedHealth = store.serverHealth ?? store.snapshot?.health
                        if let snapshot = store.snapshot {
                            let version = snapshot.serverVersion.isEmpty ? (resolvedHealth?.version ?? "") : snapshot.serverVersion
                            LabeledContent(store.tx("服务版本", "Server Version"), value: version.isEmpty ? store.tx("未知", "Unknown") : version)
                            LabeledContent(store.tx("数字员工数量", "Digital Employees"), value: "\(snapshot.managersCount)")
                            LabeledContent(store.tx("路由模式", "Routing Mode"), value: snapshot.routingMode.capitalized)
                        } else if let health = resolvedHealth, !health.version.isEmpty {
                            LabeledContent(store.tx("服务版本", "Server Version"), value: health.version)
                        }
                        if let health = resolvedHealth {
                            LabeledContent(
                                store.tx("调度器", "Scheduler"),
                                value: health.schedulerRunning ? store.tx("运行中", "Running") : store.tx("已停止", "Stopped")
                            )
                            if let spend = health.spendTodayUsd {
                                LabeledContent(store.tx("今日花费", "Spend Today"), value: String(format: "$%.2f", spend))
                            }
                        }
                        LabeledContent(store.tx("设备 ID", "Device ID"), value: active.deviceId)
                            .font(.footnote.monospaced())

                        NavigationLink {
                            OpsMonitorView(store: store)
                        } label: {
                            HStack {
                                Label(store.tx("运维监控", "Ops Monitor"), systemImage: "gauge.with.dots.needle.67percent")
                                Spacer()
                                let poolCount = store.providerPoolAccounts.count
                                let schedCount = store.schedules.filter(\.enabled).count
                                let hookCount = store.webhooks.count
                                if poolCount + schedCount + hookCount > 0 {
                                    Text("\(poolCount) pool · \(schedCount) cron · \(hookCount) hooks")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }

                        Button {
                            isSendingTestPush = true
                            LooperHaptics.impactLight()
                            Task {
                                let res = await store.sendTestPush()
                                isSendingTestPush = false
                                if (res?.sent ?? 0) > 0 {
                                    LooperHaptics.success()
                                } else {
                                    LooperHaptics.warning()
                                }
                            }
                        } label: {
                            HStack {
                                Label(store.tx("发送测试推送", "Send Test Push"), systemImage: "bell.badge.fill")
                                Spacer()
                                if isSendingTestPush {
                                    ProgressView().controlSize(.small)
                                } else if let summary = store.lastTestPushSummary {
                                    Text(summary)
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                            }
                        }
                        .disabled(isSendingTestPush || !active.scope.allowsWrites)
                    }

                    Section {
                        ForEach(active.endpoints) { endpoint in
                            HStack(spacing: 8) {
                                VStack(alignment: .leading, spacing: 3) {
                                    HStack(spacing: 6) {
                                        TransportBadge(
                                            label: endpoint.transportLabel,
                                            isPlaintextLAN: endpoint.isPlaintextLAN
                                        )
                                        if store.activeEndpointURL == endpoint.url && store.connectionState == .connected {
                                            StatusPill(store.tx("使用中", "In Use"), color: LooperTheme.success)
                                        }
                                    }
                                    Text(endpoint.url.absoluteString)
                                        .font(.caption.monospaced())
                                        .lineLimit(1)
                                    if let fpPrefix = endpoint.fingerprintPrefix {
                                        Label("Pin: \(fpPrefix)…", systemImage: "checkmark.shield.fill")
                                            .font(.caption2.monospaced())
                                            .foregroundStyle(.secondary)
                                    }
                                }
                                Spacer()
                            }
                            .swipeActions(edge: .trailing) {
                                if active.endpoints.count > 1 {
                                    Button(role: .destructive) {
                                        store.removeEndpoint(url: endpoint.url, from: active.id)
                                    } label: {
                                        Label(store.tx("移除", "Remove"), systemImage: "trash")
                                    }
                                }
                            }
                        }
                        .onMove { source, destination in
                            store.moveEndpoints(fromOffsets: source, toOffset: destination, in: active.id)
                        }

                        VStack(alignment: .leading, spacing: 8) {
                            HStack(spacing: 8) {
                                TextField("https://192.168.1.50:8767 or relay URL", text: $newEndpointURLText)
                                    .font(.footnote)
                                    .keyboardType(.URL)
                                    .textInputAutocapitalization(.never)
                                    .autocorrectionDisabled()
                                Button(store.tx("添加", "Add")) {
                                    addEndpoint(to: active.id)
                                }
                                .buttonStyle(.bordered)
                                .controlSize(.small)
                                .disabled(newEndpointURLText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                            }

                            Picker(store.tx("类型", "Type"), selection: $newEndpointKindSelection) {
                                ForEach(EndpointKindSelection.allCases) { option in
                                    Text(option.title).tag(option)
                                }
                            }
                            .pickerStyle(.segmented)

                            if !newEndpointURLText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().hasPrefix("http://") {
                                TextField(
                                    store.tx("可选 TLS SHA-256 指纹（64 位十六进制）", "Optional TLS SHA-256 Pin (64 hex chars)"),
                                    text: $newEndpointPinText
                                )
                                    .font(.caption.monospaced())
                                    .textInputAutocapitalization(.never)
                                    .autocorrectionDisabled()
                            }
                        }
                        .padding(.vertical, 2)
                    } header: {
                        HStack {
                            Text(store.tx("端点与直连优先路由", "Endpoints & Direct-First Routing"))
                            Spacer()
                            if active.endpoints.count > 1 {
                                EditButton()
                                    .font(.caption)
                                    .textCase(nil)
                            }
                        }
                    } footer: {
                        Text(
                            store.tx(
                                "在 Wi-Fi 下优先探测局域网直连（3.5 秒），失败时自动回退至直连 HTTPS 或 Relay；蜂窝网络下自动跳过局域网端点。",
                                "On Wi-Fi, Looper probes Direct LAN endpoints first (3.5 s) and falls back to Direct HTTPS or Relay. On Cellular, LAN endpoints are skipped automatically."
                            )
                        )
                    }
                }

                Section(store.tx("应用偏好", "App Preferences")) {
                    Picker(store.tx("界面语言", "Language"), selection: $store.languagePreference) {
                        Text(store.tx("跟随系统", "System")).tag(LooperLanguagePreference.system)
                        Text("中文").tag(LooperLanguagePreference.zh)
                        Text("English").tag(LooperLanguagePreference.en)
                    }
                }

                Section(store.tx("安全", "Security")) {
                    Toggle(isOn: $faceIDLockEnabled) {
                        Label(store.tx("打开应用需要面容 ID", "Require Face ID to Open"), systemImage: "faceid")
                    }
                }

                if let active = store.activeServer {
                    Section {
                        Button(role: .destructive) {
                            isConfirmingDisconnect = true
                        } label: {
                            Label(
                                store.tx("退出 \(active.name)", "Sign Out of \(active.name)"),
                                systemImage: "rectangle.portrait.and.arrow.right"
                            )
                        }
                    } footer: {
                        Text(
                            store.tx(
                                "将立即在 Looper 主机吊销当前设备令牌并从钥匙串移除。",
                                "Revokes this device's token on the Looper host and removes it from Keychain."
                            )
                        )
                    }
                }
            }
            .navigationTitle(store.tx("服务器", "Servers"))
            .task(id: store.activeServerId) {
                await store.refreshHealth()
            }
            .refreshable {
                await store.refreshBootstrap()
                await store.refreshHealth()
            }
            .overlay {
                if isPairing {
                    ProgressView(store.tx("正在连接...", "Connecting..."))
                        .padding(20)
                        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 14))
                }
            }
            .sheet(isPresented: $isShowingScanner) {
                QRScannerView { rawPayload in
                    Task { await pairFromRawURI(rawPayload) }
                }
            }
            .sheet(isPresented: $isShowingManualPair) {
                ManualPairingSheet(
                    onSubmitPairingURI: { uri in
                        try await pairFromParsedURIThrowing(uri)
                    },
                    onSubmitDirectToken: { url, token, name, alternateURLs, pinnedCertSHA256 in
                        try await connectDirectTokenThrowing(
                            url: url,
                            token: token,
                            name: name,
                            alternateURLs: alternateURLs,
                            pinnedCertSHA256: pinnedCertSHA256
                        )
                    }
                )
            }
            .confirmationDialog(
                store.tx("退出登录并吊销设备？", "Sign Out & Revoke Device?"),
                isPresented: $isConfirmingDisconnect,
                titleVisibility: .visible
            ) {
                Button(store.tx("退出登录", "Sign Out"), role: .destructive) {
                    LooperHaptics.warning()
                    Task { await store.disconnectActiveServer() }
                }
                Button(store.tx("取消", "Cancel"), role: .cancel) {}
            } message: {
                Text(
                    store.tx(
                        "此设备令牌将立即在 Looper 服务端失效。",
                        "This device token will be revoked immediately on the Looper server."
                    )
                )
            }
            .alert(store.tx("连接错误", "Connection Error"), isPresented: Binding(
                get: { pairingError != nil },
                set: { if !$0 { pairingError = nil } }
            )) {
                Button(store.tx("好", "OK"), role: .cancel) {}
            } message: {
                Text(pairingError ?? "")
            }
        }
    }

    private var connectionBadgeText: String {
        switch store.connectionState {
        case .connected: return store.tx("已连接", "connected")
        case .connecting: return store.tx("连接中", "connecting")
        case .hostOffline: return store.tx("主机离线", "host offline")
        case .disconnected: return store.tx("未连接", "disconnected")
        case .reauthRequired: return store.tx("已吊销", "revoked")
        case .error: return store.tx("异常", "error")
        }
    }

    private var connectionBadgeColor: Color {
        switch store.connectionState {
        case .connected: return LooperTheme.success
        case .connecting: return LooperTheme.info
        case .hostOffline: return LooperTheme.warning
        case .disconnected: return .secondary
        case .reauthRequired, .error: return LooperTheme.danger
        }
    }

    private func pastePairingPayloadFromClipboard() {
        #if canImport(UIKit)
        let clipboard = UIPasteboard.general.string ?? ""
        #else
        let clipboard = ""
        #endif
        let trimmed = clipboard.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            pairingError = store.tx(
                "剪贴板为空，请先复制 looper://pair?... 链接或 JSON 配对内容。",
                "Clipboard is empty. Copy a looper://pair?... link or JSON pairing payload first."
            )
            return
        }
        Task { await pairFromRawURI(trimmed) }
    }

    private func addEndpoint(to serverId: UUID) {
        let trimmed = newEndpointURLText.trimmingCharacters(in: .whitespacesAndNewlines)
        let trimmedPin = newEndpointPinText.trimmingCharacters(in: .whitespacesAndNewlines)
        do {
            let normalizedURL = try ServerProfile.validateAndNormalizeURL(
                trimmed,
                preferHTTPS: !trimmedPin.isEmpty
            )
            let endpoint = try ServerEndpoint(
                url: normalizedURL,
                kind: newEndpointKindSelection.endpointKind,
                pinnedCertSHA256: trimmedPin.isEmpty ? nil : trimmedPin
            )
            try store.addEndpoint(endpoint, to: serverId)
            newEndpointURLText = ""
            newEndpointPinText = ""
            newEndpointKindSelection = .auto
            LooperHaptics.success()
        } catch {
            LooperHaptics.error()
            pairingError = error.localizedDescription
        }
    }

    private func pairFromRawURI(_ raw: String) async {
        do {
            let parsed = try PairingURI.parse(raw)
            await pairFromParsedURI(parsed)
        } catch {
            LooperHaptics.error()
            pairingError = error.localizedDescription
        }
    }

    private func pairFromParsedURI(_ uri: PairingURI) async {
        isPairing = true
        defer { isPairing = false }
        do {
            try await pairFromParsedURIThrowing(uri)
        } catch {
            LooperHaptics.error()
            pairingError = error.localizedDescription
        }
    }

    private func pairFromParsedURIThrowing(_ uri: PairingURI) async throws {
        let deviceName: String
        let osVersion: String
        #if canImport(UIKit)
        deviceName = UIDevice.current.name
        osVersion = UIDevice.current.systemVersion
        #else
        deviceName = "iPhone"
        osVersion = "17.0"
        #endif
        let appVersion = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "1.0"
        _ = try await store.pairServer(
            uri: uri,
            deviceName: deviceName,
            osVersion: osVersion,
            appVersion: appVersion
        )
        LooperHaptics.success()
        store.selectedTab = .managerChat
    }

    private func connectDirectTokenThrowing(
        url: URL,
        token: String,
        name: String?,
        alternateURLs: [URL],
        pinnedCertSHA256: String?
    ) async throws {
        _ = try await store.connectWithDirectToken(
            serverURL: url,
            deviceToken: token,
            suggestedName: name,
            alternateURLs: alternateURLs,
            pinnedCertSHA256: pinnedCertSHA256
        )
        LooperHaptics.success()
        store.selectedTab = .managerChat
    }
}

private enum EndpointKindSelection: String, CaseIterable, Identifiable {
    case auto
    case directLAN
    case directPublic
    case relay

    var id: String { rawValue }

    var title: String {
        switch self {
        case .auto: return "Auto"
        case .directLAN: return "LAN"
        case .directPublic: return "HTTPS"
        case .relay: return "Relay"
        }
    }

    var endpointKind: EndpointKind? {
        switch self {
        case .auto: return nil
        case .directLAN: return .directLAN
        case .directPublic: return .directPublic
        case .relay: return .relay
        }
    }
}

private enum ManualPairingMode: String, CaseIterable, Identifiable {
    case pairingCode = "Pairing Code (60s)"
    case directToken = "Direct Token"

    var id: String { rawValue }
}

private struct ManualPairingSheet: View {
    let onSubmitPairingURI: (PairingURI) async throws -> Void
    let onSubmitDirectToken: (URL, String, String?, [URL], String?) async throws -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var mode: ManualPairingMode = .pairingCode
    @State private var rawURI: String = ""
    @State private var serverURLText: String = ""
    @State private var fallbackURLText: String = ""
    @State private var pinnedCertText: String = ""
    @State private var codeText: String = ""
    @State private var directTokenText: String = ""
    @State private var nameText: String = ""
    @State private var validationError: String?
    @State private var isSubmitting: Bool = false
    @State private var discoveredServices: [DiscoveredLooperService] = []
    @FocusState private var isCodeFocused: Bool

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Picker("Connection Mode", selection: $mode) {
                        ForEach(ManualPairingMode.allCases) { item in
                            Text(item.rawValue).tag(item)
                        }
                    }
                    .pickerStyle(.segmented)
                }

                if !discoveredServices.isEmpty {
                    Section("Nearby Looper Instances (Bonjour)") {
                        ForEach(discoveredServices) { service in
                            Button {
                                if let url = service.suggestedURL {
                                    serverURLText = url.absoluteString
                                }
                                if nameText.isEmpty {
                                    nameText = service.name
                                }
                                pinnedCertText = service.certFingerprintHint ?? ""
                                LooperHaptics.impactLight()
                                if mode == .pairingCode {
                                    isCodeFocused = true
                                }
                            } label: {
                                HStack {
                                    VStack(alignment: .leading, spacing: 2) {
                                        Text(service.name)
                                            .font(.subheadline.weight(.medium))
                                            .foregroundStyle(.primary)
                                        Text(service.suggestedURL?.absoluteString ?? service.domain)
                                            .font(.caption.monospaced())
                                            .foregroundStyle(.secondary)
                                        if let fpHint = service.certFingerprintHint {
                                            Label("TLS fp: \(fpHint.prefix(12))…", systemImage: "checkmark.shield.fill")
                                                .font(.caption2.monospaced())
                                                .foregroundStyle(LooperTheme.success)
                                        }
                                    }
                                    Spacer()
                                    Image(systemName: "bonjour")
                                        .foregroundStyle(LooperTheme.accent)
                                }
                            }
                        }
                    }
                }

                if mode == .pairingCode {
                    Section("Paste Pairing Link or JSON") {
                        TextField("looper://pair?url=...&code=... or {\"url\":...,\"code\":...}", text: $rawURI)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        Button {
                            #if canImport(UIKit)
                            if let pasted = UIPasteboard.general.string {
                                rawURI = pasted
                            }
                            #endif
                        } label: {
                            Label("Paste from Clipboard", systemImage: "doc.on.clipboard")
                                .font(.footnote)
                        }
                    }

                    Section {
                        TextField("https://192.168.1.50:8767 or http://my-mac.local:8767", text: $serverURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Pairing Code", text: $codeText)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .focused($isCodeFocused)
                        TextField("TLS SHA-256 Fingerprint (Optional)", text: $pinnedCertText)
                            .font(.caption.monospaced())
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Instance Name (Optional)", text: $nameText)
                    } header: {
                        Text("Or Enter Server & 60s Code (Direct or Relay)")
                    } footer: {
                        Text("Direct LAN pairing requires no Relay server. Supports self-signed HTTPS with SHA-256 pin or private LAN HTTP.")
                    }
                } else {
                    Section {
                        TextField("https://192.168.1.50:8767 or http://my-mac.local:8767", text: $serverURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        SecureField("looper_dev_...", text: $directTokenText)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("TLS SHA-256 Fingerprint (Optional)", text: $pinnedCertText)
                            .font(.caption.monospaced())
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Fallback URL (Optional, e.g. Relay or Direct HTTPS)", text: $fallbackURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Instance Name (Optional)", text: $nameText)
                    } header: {
                        Text("Direct Device Token")
                    } footer: {
                        Text("Verifies the token via GET /api/mobile/bootstrap and saves it to Keychain. Public servers require HTTPS; private LAN supports self-signed HTTPS pin or HTTP.")
                    }
                }

                if let validationError {
                    Section {
                        Text(validationError)
                            .font(.footnote)
                            .foregroundStyle(LooperTheme.danger)
                    }
                }
            }
            .navigationTitle("Connect Looper")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                        .disabled(isSubmitting)
                }
                ToolbarItem(placement: .confirmationAction) {
                    if isSubmitting {
                        ProgressView()
                    } else {
                        Button(mode == .pairingCode ? "Pair" : "Connect") {
                            Task { await submit() }
                        }
                    }
                }
            }
            .interactiveDismissDisabled(isSubmitting)
            .task {
                #if canImport(Network)
                let browser = NetworkBonjourBrowser()
                for await services in browser.discover() {
                    discoveredServices = services
                }
                #endif
            }
        }
    }

    @MainActor
    private func submit() async {
        guard !isSubmitting else { return }
        validationError = nil
        if mode == .pairingCode {
            let uri: PairingURI
            do {
                let trimmedRaw = rawURI.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmedRaw.isEmpty {
                    uri = try PairingURI.parse(trimmedRaw)
                } else {
                    let trimmedPin = pinnedCertText.trimmingCharacters(in: .whitespacesAndNewlines)
                    let normalizedURL = try ServerProfile.validateAndNormalizeURL(
                        serverURLText,
                        preferHTTPS: !trimmedPin.isEmpty
                    )
                    uri = try PairingURI(
                        serverURL: normalizedURL,
                        code: codeText,
                        suggestedName: nameText,
                        pinnedCertSHA256: trimmedPin.isEmpty ? nil : trimmedPin
                    )
                }
            } catch {
                validationError = error.localizedDescription
                return
            }

            isSubmitting = true
            defer { isSubmitting = false }
            do {
                try await onSubmitPairingURI(uri)
                dismiss()
            } catch {
                LooperHaptics.error()
                validationError = error.localizedDescription
            }
        } else {
            let trimmedURL = serverURLText.trimmingCharacters(in: .whitespacesAndNewlines)
            let trimmedPin = pinnedCertText.trimmingCharacters(in: .whitespacesAndNewlines)
            let url: URL
            do {
                url = try ServerProfile.validateAndNormalizeURL(
                    trimmedURL,
                    preferHTTPS: !trimmedPin.isEmpty
                )
            } catch {
                validationError = error.localizedDescription
                return
            }

            let trimmedToken = directTokenText.trimmingCharacters(in: .whitespacesAndNewlines)
            guard trimmedToken.hasPrefix("looper_dev_") else {
                validationError = DirectTokenError.invalidPrefix.localizedDescription
                return
            }

            var alternates: [URL] = []
            let trimmedFallback = fallbackURLText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmedFallback.isEmpty {
                do {
                    alternates.append(try ServerProfile.validateAndNormalizeURL(trimmedFallback))
                } catch {
                    validationError = error.localizedDescription
                    return
                }
            }

            let trimmedName = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmedPin.isEmpty {
                do {
                    _ = try ServerEndpoint.normalizeCertSHA256(trimmedPin)
                } catch {
                    validationError = error.localizedDescription
                    return
                }
            }
            isSubmitting = true
            defer { isSubmitting = false }
            do {
                try await onSubmitDirectToken(
                    url,
                    trimmedToken,
                    trimmedName.isEmpty ? nil : trimmedName,
                    alternates,
                    trimmedPin.isEmpty ? nil : trimmedPin
                )
                dismiss()
            } catch {
                LooperHaptics.error()
                validationError = error.localizedDescription
            }
        }
    }
}
