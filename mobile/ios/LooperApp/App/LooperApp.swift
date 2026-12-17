import LocalAuthentication
import LooperKit
import SwiftUI

@main
struct LooperApp: App {
    #if canImport(UIKit)
    @UIApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    #endif

    @Environment(\.scenePhase) private var scenePhase
    @AppStorage("looper.ios.face_id_lock") private var faceIDLockEnabled: Bool = false

    @State private var store: LooperStore
    @State private var isUnlocked: Bool
    @State private var lastScenePhase: ScenePhase = .active
    @State private var authErrorMessage: String?
    @State private var incomingURLError: String?

    private var isLocked: Bool {
        faceIDLockEnabled && !isUnlocked
    }

    init() {
        #if targetEnvironment(simulator)
        let simConfig = SimulatorLaunchConfig.parse(arguments: ProcessInfo.processInfo.arguments)
        let useEphemeralSimStores = simConfig?.hasServerPairing == true
        let tokenStore: any TokenStore = useEphemeralSimStores
            ? InMemoryTokenStore()
            : KeychainTokenStore(service: "dev.looper.ios.device-tokens")
        let profileStore: any ServerProfileStore = useEphemeralSimStores
            ? InMemoryServerProfileStore()
            : UserDefaultsServerProfileStore()
        #else
        let tokenStore: any TokenStore = KeychainTokenStore(service: "dev.looper.ios.device-tokens")
        let profileStore: any ServerProfileStore = UserDefaultsServerProfileStore()
        #endif
        let initialStore = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore
        )
        var lockRequired = UserDefaults.standard.bool(forKey: "looper.ios.face_id_lock")
        #if targetEnvironment(simulator)
        if let simConfig {
            _ = initialStore.applySimulatorLaunchConfig(simConfig)
            lockRequired = false
        }
        #endif
        _store = State(initialValue: initialStore)
        _isUnlocked = State(initialValue: !lockRequired)
    }

    var body: some Scene {
        WindowGroup {
            ZStack {
                RootTabView(store: store, faceIDLockEnabled: $faceIDLockEnabled)
                    .disabled(isLocked)
                    .blur(radius: isLocked ? 14 : 0)

                if isLocked {
                    BiometricLockOverlay(
                        store: store,
                        errorMessage: authErrorMessage,
                        onUnlock: { Task { await authenticateWithBiometrics() } }
                    )
                    .transition(.opacity)
                }
            }
            .task {
                #if canImport(UIKit)
                appDelegate.attachStore(store)
                #endif
                if isLocked {
                    await authenticateWithBiometrics()
                }
                await syncIfUnlocked()
            }
            .onChange(of: scenePhase) { oldPhase, newPhase in
                switch newPhase {
                case .active:
                    let returningFromBackground = lastScenePhase == .background || oldPhase == .background
                    lastScenePhase = .active
                    let needsReconnect = store.connectionState != .connected || !store.isEventStreamActive
                    guard returningFromBackground || needsReconnect || isLocked else {
                        break
                    }
                    Task {
                        if isLocked {
                            await authenticateWithBiometrics()
                        }
                        await syncIfUnlocked()
                    }
                case .background:
                    lastScenePhase = .background
                    store.stopEventStream()
                    store.stopNetworkMonitoring()
                    if faceIDLockEnabled {
                        isUnlocked = false
                    }
                case .inactive:
                    // Preserve `lastScenePhase` across transient `.inactive` transitions
                    // (Control Center, Face ID, Local Network permission dialog) so
                    // `.active -> .inactive -> .active` never churns a healthy SSE stream,
                    // while `.background -> .inactive -> .active` still triggers full resync.
                    break
                @unknown default:
                    break
                }
            }
            .onOpenURL { url in
                if store.handleShareURL(url) {
                    return
                }
                if store.handleDeepLinkURL(url) {
                    return
                }
                do {
                    _ = try store.handleIncomingURL(url)
                } catch {
                    incomingURLError = error.localizedDescription
                }
            }
            .sheet(item: Binding(
                get: { isLocked ? nil : store.pendingIncomingPairingURI },
                set: { store.pendingIncomingPairingURI = $0 }
            )) { pairingURI in
                IncomingPairingConfirmSheet(pairingURI: pairingURI, store: store)
            }
            .sheet(item: Binding(
                get: { isLocked ? nil : store.pendingConfirmation },
                set: { if $0 == nil { store.dismissPendingConfirmation() } }
            )) { challenge in
                ConfirmationChallengeSheet(challenge: challenge, store: store)
            }
            .alert(store.tx("无效的配对链接", "Invalid Pairing Link"), isPresented: Binding(
                get: { incomingURLError != nil },
                set: { if !$0 { incomingURLError = nil } }
            )) {
                Button(store.tx("好", "OK"), role: .cancel) {}
            } message: {
                Text(incomingURLError ?? "")
            }
        }
    }

    @MainActor
    private func syncIfUnlocked() async {
        guard !isLocked, store.activeServer != nil else { return }
        store.startNetworkMonitoring()
        await store.handleForegroundResume()
        guard !isLocked, store.activeServer != nil else { return }
        if store.connectionState == .connected && !store.isEventStreamActive {
            store.startEventStream()
        }
    }

    @MainActor
    private func authenticateWithBiometrics() async {
        let context = LAContext()
        var error: NSError?
        let reason = store.tx(
            "解锁 Looper 以访问已连接的智能体与审批。",
            "Unlock Looper to access your connected agents and approvals."
        )

        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else {
            authErrorMessage = error?.localizedDescription
                ?? store.tx("当前设备不可用生物识别认证。", "Biometric authentication is unavailable.")
            return
        }

        do {
            let success = try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            if success {
                authErrorMessage = nil
                withAnimation(.easeOut(duration: 0.2)) {
                    isUnlocked = true
                }
                await syncIfUnlocked()
            }
        } catch {
            authErrorMessage = error.localizedDescription
        }
    }
}

/// Primary adaptive navigation shell:
/// - iPad (`horizontalSizeClass == .regular`): multi-column `NavigationSplitView` sidebar + workspace detail
/// - iPhone (`horizontalSizeClass == .compact`): compact 4-tab `TabView` (Manager / Workbench / Inbox / Servers)
struct RootTabView: View {
    @Bindable var store: LooperStore
    @Binding var faceIDLockEnabled: Bool
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass

    var body: some View {
        Group {
            if horizontalSizeClass == .regular {
                regularSplitShell
            } else {
                compactTabShell
            }
        }
        .tint(LooperTheme.accent)
        .safeAreaInset(edge: .top) {
            connectionStatusBanner
        }
    }

    private var activeWorkbenchBadgeCount: Int {
        store.workbenchTasks.filter {
            $0.group == "in_progress" || $0.group == "needs_you" || $0.hasCostHold
        }.count
    }

    private var compactTabShell: some View {
        TabView(selection: $store.selectedTab) {
            ManagerChatView(store: store)
                .tabItem {
                    Label(store.tx("秘书", "Secretary"), systemImage: "sparkles")
                }
                .tag(AppTab.managerChat)

            WorkbenchView(store: store)
                .tabItem {
                    Label(store.tx("工作台", "Workbench"), systemImage: "hammer.fill")
                }
                .tag(AppTab.workbench)

            InboxView(store: store)
                .tabItem {
                    Label(store.tx("待你处理", "Needs You"), systemImage: "tray.full.fill")
                }
                .badge(store.inboxBadgeCount)
                .tag(AppTab.inbox)

            ServersView(store: store, faceIDLockEnabled: $faceIDLockEnabled)
                .tabItem {
                    Label(store.tx("服务器", "Servers"), systemImage: "server.rack")
                }
                .tag(AppTab.servers)
        }
    }

    private var regularSplitShell: some View {
        NavigationSplitView {
            List(selection: Binding<AppTab?>(
                get: { store.selectedTab },
                set: { if let tab = $0 { store.selectedTab = tab } }
            )) {
                Section(store.tx("工作区", "Workspace")) {
                    NavigationLink(value: AppTab.managerChat) {
                        Label(store.tx("秘书", "Secretary"), systemImage: "sparkles")
                    }
                    NavigationLink(value: AppTab.workbench) {
                        HStack {
                            Label(store.tx("工作台", "Workbench"), systemImage: "hammer.fill")
                            Spacer()
                            if activeWorkbenchBadgeCount > 0 {
                                Text("\(activeWorkbenchBadgeCount)")
                                    .font(.caption2.monospacedDigit().weight(.semibold))
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                    NavigationLink(value: AppTab.inbox) {
                        HStack {
                            Label(store.tx("待你处理", "Needs You"), systemImage: "tray.full.fill")
                            Spacer()
                            if store.inboxBadgeCount > 0 {
                                Text("\(store.inboxBadgeCount)")
                                    .font(.caption2.monospacedDigit().weight(.bold))
                                    .foregroundStyle(.white)
                                    .padding(.horizontal, 7)
                                    .padding(.vertical, 2)
                                    .background(LooperTheme.warning, in: Capsule())
                            }
                        }
                    }
                    NavigationLink(value: AppTab.servers) {
                        Label(store.tx("服务器", "Servers"), systemImage: "server.rack")
                    }
                }

                if let activeServer = store.activeServer {
                    Section(store.tx("当前连接主机", "Connected Host")) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(activeServer.name)
                                .font(.subheadline.weight(.semibold))
                                .lineLimit(1)
                            HStack(spacing: 6) {
                                Circle()
                                    .fill(store.connectionState == .connected ? LooperTheme.success : LooperTheme.warning)
                                    .frame(width: 8, height: 8)
                                Text(store.activeTransportLabel)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                            }
                        }
                        .padding(.vertical, 2)
                    }
                }
            }
            .listStyle(.sidebar)
            .navigationTitle("Looper")
        } detail: {
            switch store.selectedTab {
            case .managerChat:
                ManagerChatView(store: store)
            case .workbench:
                WorkbenchView(store: store)
            case .inbox:
                InboxView(store: store)
            case .servers:
                ServersView(store: store, faceIDLockEnabled: $faceIDLockEnabled)
            }
        }
        .navigationSplitViewStyle(.balanced)
    }

    @ViewBuilder
    private var connectionStatusBanner: some View {
        if case .reauthRequired(let message) = store.connectionState {
            ReauthBanner(
                message: message,
                buttonTitle: store.tx("重新配对", "Re-pair")
            ) {
                store.selectedTab = .servers
            }
        } else if case .hostOffline(let slug, let message) = store.connectionState {
            HostOfflineBanner(
                slug: slug,
                message: message,
                title: slug.map { store.tx("主机「\($0)」离线", "Host '\($0)' Offline") } ?? store.tx("主机离线", "Host Offline"),
                retryTitle: store.tx("重试", "Retry"),
                isRetrying: store.isRefreshing
            ) {
                Task {
                    await store.refreshBootstrap()
                    if store.connectionState == .connected {
                        store.startEventStream()
                    }
                }
            }
        }
    }
}

private struct ReauthBanner: View {
    let message: String
    let buttonTitle: String
    let onOpenServers: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(LooperTheme.warning)
            Text(message)
                .font(.caption)
                .lineLimit(2)
            Spacer(minLength: 4)
            Button(buttonTitle, action: onOpenServers)
                .font(.caption.weight(.semibold))
                .buttonStyle(.borderedProminent)
                .controlSize(.mini)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 8)
        .background(.ultraThinMaterial)
        .overlay(alignment: .bottom) {
            Divider()
        }
    }
}

private struct IncomingPairingConfirmSheet: View {
    let pairingURI: PairingURI
    @Bindable var store: LooperStore
    @Environment(\.dismiss) private var dismiss
    @State private var isPairing: Bool = false
    @State private var errorMessage: String?

    var body: some View {
        NavigationStack {
            VStack(spacing: 20) {
                Image(systemName: "link.badge.plus")
                    .font(.system(size: 44, weight: .light))
                    .foregroundStyle(LooperTheme.accent)
                    .padding(.top, 12)

                Text(store.tx("配对此 Looper 实例？", "Pair Looper Instance?"))
                    .font(.title3.weight(.semibold))

                VStack(alignment: .leading, spacing: 8) {
                    if let name = pairingURI.suggestedName {
                        LabeledContent(store.tx("实例名称", "Instance"), value: name)
                    }
                    LabeledContent(store.tx("主地址", "Primary URL"), value: pairingURI.serverURL.absoluteString)
                        .lineLimit(1)
                    if !pairingURI.alternateURLs.isEmpty {
                        LabeledContent(
                            store.tx("备用端点", "Alternates"),
                            value: store.tx("\(pairingURI.alternateURLs.count) 个端点", "\(pairingURI.alternateURLs.count) endpoint(s)")
                        )
                    }
                    if let fpPrefix = pairingURI.endpoints.compactMap(\.fingerprintPrefix).first {
                        LabeledContent(store.tx("TLS 指纹", "TLS Pin")) {
                            Label("\(fpPrefix)…", systemImage: "checkmark.shield.fill")
                                .font(.caption.monospaced())
                                .foregroundStyle(LooperTheme.success)
                        }
                    }
                    LabeledContent(store.tx("配对码", "Pairing Code"), value: pairingURI.code)
                        .font(.footnote.monospaced())
                }
                .padding(14)
                .background(LooperTheme.secondaryBackground, in: RoundedRectangle(cornerRadius: 14, style: .continuous))

                if let errorMessage {
                    Text(errorMessage)
                        .font(.footnote)
                        .foregroundStyle(LooperTheme.danger)
                        .multilineTextAlignment(.center)
                }

                Spacer()

                Button {
                    Task { await confirmPairing() }
                } label: {
                    Group {
                        if isPairing {
                            ProgressView()
                        } else {
                            Label(store.tx("确认并配对", "Confirm & Pair"), systemImage: "checkmark.circle.fill")
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 6)
                }
                .buttonStyle(.borderedProminent)
                .disabled(isPairing)
            }
            .padding(20)
            .navigationTitle(store.tx("链接配对", "Deep-Link Pairing"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(store.tx("取消", "Cancel")) {
                        store.pendingIncomingPairingURI = nil
                        dismiss()
                    }
                }
            }
        }
        .presentationDetents([.medium])
    }

    private func confirmPairing() async {
        isPairing = true
        errorMessage = nil
        defer { isPairing = false }
        do {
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
                uri: pairingURI,
                deviceName: deviceName,
                osVersion: osVersion,
                appVersion: appVersion
            )
            LooperHaptics.success()
            store.selectedTab = .managerChat
            dismiss()
        } catch {
            LooperHaptics.error()
            errorMessage = error.localizedDescription
        }
    }
}

private struct BiometricLockOverlay: View {
    let store: LooperStore
    let errorMessage: String?
    let onUnlock: () -> Void

    var body: some View {
        VStack(spacing: 18) {
            Image(systemName: "faceid")
                .font(.system(size: 52, weight: .light))
                .foregroundStyle(LooperTheme.accent)

            Text(store.tx("Looper 已锁定", "Looper Locked"))
                .font(.title2.weight(.semibold))

            if let errorMessage {
                Text(errorMessage)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 32)
            }

            Button {
                onUnlock()
            } label: {
                Label(store.tx("使用面容 ID 解锁", "Unlock with Face ID"), systemImage: "lock.open.fill")
                    .font(.headline)
                    .padding(.horizontal, 20)
                    .padding(.vertical, 10)
            }
            .buttonStyle(.borderedProminent)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(LooperTheme.background.opacity(0.92))
    }
}
