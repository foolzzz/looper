import LooperKit
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// Primary Tab 4: Multi-instance switcher, QR/manual pairing, health summary, Face ID lock, and sign-out.
struct ServersView: View {
    @Bindable var store: LooperStore
    @Binding var faceIDLockEnabled: Bool

    @State private var isShowingScanner: Bool = false
    @State private var isShowingManualPair: Bool = false
    @State private var isConfirmingDisconnect: Bool = false
    @State private var pairingError: String?
    @State private var isPairing: Bool = false

    var body: some View {
        NavigationStack {
            List {
                Section("Connected Instances") {
                    if store.servers.isEmpty {
                        Text("No Looper instances paired yet.")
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
                                                server.scope == .full ? "Full" : "Read Only",
                                                color: server.scope == .full ? LooperTheme.success : LooperTheme.warning
                                            )
                                        }
                                        Text(server.baseURL.absoluteString)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                            .lineLimit(1)
                                        Text("Device: \(server.deviceId)")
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
                        Label("Scan Pairing QR Code", systemImage: "qrcode.viewfinder")
                    }
                    .disabled(isPairing)

                    Button {
                        isShowingManualPair = true
                    } label: {
                        Label("Pair Manually (URL & Code)", systemImage: "keyboard")
                    }
                    .disabled(isPairing)
                }

                if let active = store.activeServer {
                    Section("Active Instance Health") {
                        LabeledContent("Status") {
                            StatusPill(connectionBadgeText, color: connectionBadgeColor)
                        }
                        if let snapshot = store.snapshot {
                            LabeledContent("Server Version", value: snapshot.serverVersion.isEmpty ? "Unknown" : snapshot.serverVersion)
                            LabeledContent("Managers", value: "\(snapshot.managersCount)")
                            LabeledContent("Routing Mode", value: snapshot.routingMode.capitalized)
                            if let health = snapshot.health {
                                LabeledContent("Scheduler", value: health.schedulerRunning ? "Running" : "Stopped")
                                if let spend = health.spendTodayUsd {
                                    LabeledContent("Spend Today", value: String(format: "$%.2f", spend))
                                }
                            }
                        }
                        LabeledContent("Device ID", value: active.deviceId)
                            .font(.footnote.monospaced())
                    }
                }

                Section("Security") {
                    Toggle(isOn: $faceIDLockEnabled) {
                        Label("Require Face ID to Open", systemImage: "faceid")
                    }
                }

                if let active = store.activeServer {
                    Section {
                        Button(role: .destructive) {
                            isConfirmingDisconnect = true
                        } label: {
                            Label("Sign Out of \(active.name)", systemImage: "rectangle.portrait.and.arrow.right")
                        }
                    } footer: {
                        Text("Revokes this device's token on the Looper host and removes it from Keychain.")
                    }
                }
            }
            .navigationTitle("Servers")
            .overlay {
                if isPairing {
                    ProgressView("Pairing device...")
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
                ManualPairingSheet { uri in
                    Task { await pairFromParsedURI(uri) }
                }
            }
            .confirmationDialog(
                "Sign Out & Revoke Device?",
                isPresented: $isConfirmingDisconnect,
                titleVisibility: .visible
            ) {
                Button("Sign Out", role: .destructive) {
                    LooperHaptics.warning()
                    Task { await store.disconnectActiveServer() }
                }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("This device token will be revoked immediately on the Looper server.")
            }
            .alert("Pairing Failed", isPresented: Binding(
                get: { pairingError != nil },
                set: { if !$0 { pairingError = nil } }
            )) {
                Button("OK", role: .cancel) {}
            } message: {
                Text(pairingError ?? "")
            }
        }
    }

    private var connectionBadgeText: String {
        switch store.connectionState {
        case .connected: return "connected"
        case .connecting: return "connecting"
        case .disconnected: return "disconnected"
        case .reauthRequired: return "revoked"
        case .error: return "error"
        }
    }

    private var connectionBadgeColor: Color {
        switch store.connectionState {
        case .connected: return LooperTheme.success
        case .connecting: return LooperTheme.info
        case .disconnected: return .secondary
        case .reauthRequired, .error: return LooperTheme.danger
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
        } catch {
            LooperHaptics.error()
            pairingError = error.localizedDescription
        }
    }
}

private struct ManualPairingSheet: View {
    let onSubmit: (PairingURI) -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var rawURI: String = ""
    @State private var serverURLText: String = "https://"
    @State private var codeText: String = ""
    @State private var nameText: String = ""
    @State private var validationError: String?

    var body: some View {
        NavigationStack {
            Form {
                Section("Paste Pairing URI") {
                    TextField("looper://pair?url=...&code=...", text: $rawURI)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                }

                Section("Or Enter Server & 60s Code") {
                    TextField("https://looper.example.com", text: $serverURLText)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    TextField("Pairing Code", text: $codeText)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    TextField("Instance Name (Optional)", text: $nameText)
                }

                if let validationError {
                    Section {
                        Text(validationError)
                            .font(.footnote)
                            .foregroundStyle(LooperTheme.danger)
                    }
                }
            }
            .navigationTitle("Pair Manually")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Pair") { submit() }
                }
            }
        }
    }

    private func submit() {
        do {
            let uri: PairingURI
            let trimmedRaw = rawURI.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmedRaw.isEmpty {
                uri = try PairingURI.parse(trimmedRaw)
            } else {
                guard let url = URL(string: serverURLText.trimmingCharacters(in: .whitespacesAndNewlines)) else {
                    validationError = "Please enter a valid server URL."
                    return
                }
                uri = try PairingURI(serverURL: url, code: codeText, suggestedName: nameText)
            }
            onSubmit(uri)
            dismiss()
        } catch {
            validationError = error.localizedDescription
        }
    }
}
