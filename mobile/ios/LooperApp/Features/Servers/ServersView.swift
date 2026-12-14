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
    @State private var newFallbackURLText: String = ""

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
                                        if !server.alternateURLs.isEmpty {
                                            Text("\(server.alternateURLs.count) fallback endpoint(s)")
                                                .font(.caption2)
                                                .foregroundStyle(.secondary)
                                        }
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
                        pastePairingPayloadFromClipboard()
                    } label: {
                        Label("Paste Pairing Link or JSON", systemImage: "doc.on.clipboard")
                    }
                    .disabled(isPairing)

                    Button {
                        isShowingManualPair = true
                    } label: {
                        Label("Nearby / Manual / Direct Token", systemImage: "network")
                    }
                    .disabled(isPairing)
                }

                if let active = store.activeServer {
                    Section("Active Instance Health") {
                        LabeledContent("Status") {
                            StatusPill(connectionBadgeText, color: connectionBadgeColor)
                        }
                        if let activeEndpoint = store.activeEndpointURL {
                            LabeledContent(store.isUsingFallbackEndpoint ? "Active (Fallback)" : "Active Endpoint") {
                                Text(activeEndpoint.host ?? activeEndpoint.absoluteString)
                                    .font(.caption.monospaced())
                                    .foregroundStyle(store.isUsingFallbackEndpoint ? LooperTheme.warning : .secondary)
                            }
                        }
                        let resolvedHealth = store.serverHealth ?? store.snapshot?.health
                        if let snapshot = store.snapshot {
                            let version = snapshot.serverVersion.isEmpty ? (resolvedHealth?.version ?? "") : snapshot.serverVersion
                            LabeledContent("Server Version", value: version.isEmpty ? "Unknown" : version)
                            LabeledContent("Managers", value: "\(snapshot.managersCount)")
                            LabeledContent("Routing Mode", value: snapshot.routingMode.capitalized)
                        } else if let health = resolvedHealth, !health.version.isEmpty {
                            LabeledContent("Server Version", value: health.version)
                        }
                        if let health = resolvedHealth {
                            LabeledContent("Scheduler", value: health.schedulerRunning ? "Running" : "Stopped")
                            if let spend = health.spendTodayUsd {
                                LabeledContent("Spend Today", value: String(format: "$%.2f", spend))
                            }
                        }
                        LabeledContent("Device ID", value: active.deviceId)
                            .font(.footnote.monospaced())
                    }

                    Section {
                        LabeledContent("Primary") {
                            Text(active.baseURL.absoluteString)
                                .font(.caption.monospaced())
                                .lineLimit(1)
                        }

                        ForEach(active.alternateURLs, id: \.self) { altURL in
                            HStack {
                                VStack(alignment: .leading, spacing: 2) {
                                    Text("Fallback")
                                        .font(.caption2.weight(.semibold))
                                        .foregroundStyle(.secondary)
                                    Text(altURL.absoluteString)
                                        .font(.caption.monospaced())
                                        .lineLimit(1)
                                }
                                Spacer()
                                if store.activeEndpointURL == altURL {
                                    StatusPill("In Use", color: LooperTheme.warning)
                                }
                            }
                            .swipeActions(edge: .trailing) {
                                Button(role: .destructive) {
                                    store.removeAlternateURL(altURL, from: active.id)
                                } label: {
                                    Label("Remove", systemImage: "trash")
                                }
                            }
                        }

                        HStack(spacing: 8) {
                            TextField("https://mac.tailnet.ts.net", text: $newFallbackURLText)
                                .font(.footnote)
                                .keyboardType(.URL)
                                .textInputAutocapitalization(.never)
                                .autocorrectionDisabled()
                            Button("Add") {
                                addFallbackEndpoint(to: active.id)
                            }
                            .buttonStyle(.bordered)
                            .controlSize(.small)
                            .disabled(newFallbackURLText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        }
                    } header: {
                        Text("Endpoints & Auto-Failover")
                    } footer: {
                        Text("Looper tries the primary URL first (e.g., Cloudflare Tunnel) and falls back to alternate URLs (e.g., Tailscale or LAN HTTPS) on transport errors.")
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
            .task(id: store.activeServerId) {
                await store.refreshHealth()
            }
            .refreshable {
                await store.refreshBootstrap()
                await store.refreshHealth()
            }
            .overlay {
                if isPairing {
                    ProgressView("Connecting...")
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
                    onSubmitDirectToken: { url, token, name, alternateURLs in
                        try await connectDirectTokenThrowing(
                            url: url,
                            token: token,
                            name: name,
                            alternateURLs: alternateURLs
                        )
                    }
                )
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
            .alert("Connection Error", isPresented: Binding(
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

    private func pastePairingPayloadFromClipboard() {
        #if canImport(UIKit)
        let clipboard = UIPasteboard.general.string ?? ""
        #else
        let clipboard = ""
        #endif
        let trimmed = clipboard.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            pairingError = "Clipboard is empty. Copy a looper://pair?... link or JSON pairing payload first."
            return
        }
        Task { await pairFromRawURI(trimmed) }
    }

    private func addFallbackEndpoint(to serverId: UUID) {
        let trimmed = newFallbackURLText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let url = URL(string: trimmed) else {
            pairingError = "Please enter a valid HTTPS fallback URL."
            return
        }
        do {
            try store.addAlternateURL(url, to: serverId)
            newFallbackURLText = ""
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
        alternateURLs: [URL]
    ) async throws {
        _ = try await store.connectWithDirectToken(
            serverURL: url,
            deviceToken: token,
            suggestedName: name,
            alternateURLs: alternateURLs
        )
        LooperHaptics.success()
        store.selectedTab = .managerChat
    }
}

private enum ManualPairingMode: String, CaseIterable, Identifiable {
    case pairingCode = "Pairing Code (60s)"
    case directToken = "Direct Token"

    var id: String { rawValue }
}

private struct ManualPairingSheet: View {
    let onSubmitPairingURI: (PairingURI) async throws -> Void
    let onSubmitDirectToken: (URL, String, String?, [URL]) async throws -> Void
    @Environment(\.dismiss) private var dismiss

    @State private var mode: ManualPairingMode = .pairingCode
    @State private var rawURI: String = ""
    @State private var serverURLText: String = ""
    @State private var fallbackURLText: String = ""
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

                    Section("Or Enter Server & 60s Code") {
                        TextField("https://looper.example.com", text: $serverURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Pairing Code", text: $codeText)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                            .focused($isCodeFocused)
                        TextField("Instance Name (Optional)", text: $nameText)
                    }
                } else {
                    Section {
                        TextField("https://looper.example.com", text: $serverURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        SecureField("looper_dev_...", text: $directTokenText)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Fallback URL (Optional, e.g. Tailscale)", text: $fallbackURLText)
                            .keyboardType(.URL)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled()
                        TextField("Instance Name (Optional)", text: $nameText)
                    } header: {
                        Text("Direct Device Token")
                    } footer: {
                        Text("Verifies the token via GET /api/mobile/bootstrap and saves it to Keychain. Remote URLs require HTTPS.")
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
                    guard let url = URL(string: serverURLText.trimmingCharacters(in: .whitespacesAndNewlines)) else {
                        validationError = "Please enter a valid server URL."
                        return
                    }
                    uri = try PairingURI(serverURL: url, code: codeText, suggestedName: nameText)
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
            guard let url = URL(string: trimmedURL) else {
                validationError = "Please enter a valid server URL."
                return
            }
            do {
                _ = try ServerProfile.validateAndNormalizeURL(url)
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
                guard let fallbackURL = URL(string: trimmedFallback) else {
                    validationError = "Fallback URL is invalid."
                    return
                }
                do {
                    alternates.append(try ServerProfile.validateAndNormalizeURL(fallbackURL))
                } catch {
                    validationError = error.localizedDescription
                    return
                }
            }

            let trimmedName = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
            isSubmitting = true
            defer { isSubmitting = false }
            do {
                try await onSubmitDirectToken(url, trimmedToken, trimmedName.isEmpty ? nil : trimmedName, alternates)
                dismiss()
            } catch {
                LooperHaptics.error()
                validationError = error.localizedDescription
            }
        }
    }
}
