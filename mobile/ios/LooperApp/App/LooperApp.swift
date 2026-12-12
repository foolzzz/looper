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
    @State private var isUnlocked: Bool = true
    @State private var authErrorMessage: String?

    init() {
        let tokenStore = KeychainTokenStore(service: "dev.looper.ios.device-tokens")
        let profileStore = UserDefaultsServerProfileStore()
        _store = State(
            initialValue: LooperStore(
                tokenStore: tokenStore,
                profileStore: profileStore
            )
        )
    }

    var body: some Scene {
        WindowGroup {
            ZStack {
                RootTabView(store: store, faceIDLockEnabled: $faceIDLockEnabled)
                    .disabled(faceIDLockEnabled && !isUnlocked)
                    .blur(radius: (faceIDLockEnabled && !isUnlocked) ? 14 : 0)

                if faceIDLockEnabled && !isUnlocked {
                    BiometricLockOverlay(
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
                if faceIDLockEnabled {
                    isUnlocked = false
                    await authenticateWithBiometrics()
                }
                if store.activeServer != nil {
                    await store.handleForegroundResume()
                    store.startEventStream()
                }
            }
            .onChange(of: scenePhase) { _, newPhase in
                switch newPhase {
                case .active:
                    Task {
                        if faceIDLockEnabled && !isUnlocked {
                            await authenticateWithBiometrics()
                        }
                        await store.handleForegroundResume()
                        store.startEventStream()
                    }
                case .background:
                    store.stopEventStream()
                    if faceIDLockEnabled {
                        isUnlocked = false
                    }
                default:
                    break
                }
            }
        }
    }

    @MainActor
    private func authenticateWithBiometrics() async {
        let context = LAContext()
        var error: NSError?
        let reason = "Unlock Looper to access your connected agents and approvals."

        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: &error) else {
            authErrorMessage = error?.localizedDescription ?? "Biometric authentication is unavailable."
            return
        }

        do {
            let success = try await context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason)
            if success {
                authErrorMessage = nil
                withAnimation(.easeOut(duration: 0.2)) {
                    isUnlocked = true
                }
            }
        } catch {
            authErrorMessage = error.localizedDescription
        }
    }
}

/// Primary 4-tab navigation shell (Manager / Workbench / Inbox / Servers).
struct RootTabView: View {
    @Bindable var store: LooperStore
    @Binding var faceIDLockEnabled: Bool

    var body: some View {
        TabView(selection: $store.selectedTab) {
            ManagerChatView(store: store)
                .tabItem {
                    Label("Manager", systemImage: "sparkles")
                }
                .tag(AppTab.managerChat)

            WorkbenchView(store: store)
                .tabItem {
                    Label("Workbench", systemImage: "hammer.fill")
                }
                .tag(AppTab.workbench)

            InboxView(store: store)
                .tabItem {
                    Label("Needs You", systemImage: "tray.full.fill")
                }
                .badge(store.inboxBadgeCount)
                .tag(AppTab.inbox)

            ServersView(store: store, faceIDLockEnabled: $faceIDLockEnabled)
                .tabItem {
                    Label("Servers", systemImage: "server.rack")
                }
                .tag(AppTab.servers)
        }
        .tint(LooperTheme.accent)
        .safeAreaInset(edge: .top) {
            if case .reauthRequired(let message) = store.connectionState {
                ReauthBanner(message: message) {
                    store.selectedTab = .servers
                }
            }
        }
    }
}

private struct ReauthBanner: View {
    let message: String
    let onOpenServers: () -> Void

    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "exclamationmark.triangle.fill")
                .foregroundStyle(LooperTheme.warning)
            Text(message)
                .font(.caption)
                .lineLimit(2)
            Spacer(minLength: 4)
            Button("Re-pair", action: onOpenServers)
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

private struct BiometricLockOverlay: View {
    let errorMessage: String?
    let onUnlock: () -> Void

    var body: some View {
        VStack(spacing: 18) {
            Image(systemName: "faceid")
                .font(.system(size: 52, weight: .light))
                .foregroundStyle(LooperTheme.accent)

            Text("Looper Locked")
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
                Label("Unlock with Face ID", systemImage: "lock.open.fill")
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
