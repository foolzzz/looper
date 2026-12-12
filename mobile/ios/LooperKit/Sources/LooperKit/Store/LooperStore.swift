import Foundation
import Observation

/// Top-level mobile navigation tabs (strictly aligned with RFC M-D10).
public enum AppTab: String, CaseIterable, Sendable, Hashable {
    case managerChat
    case workbench
    case inbox
    case servers
}

/// Live connection state of the currently selected Looper server.
public enum ConnectionState: Sendable, Equatable {
    case disconnected
    case connecting
    case connected
    case reauthRequired(String)
    case error(String)
}

/// Persists the list of paired `ServerProfile`s (tokens live separately in `TokenStore`).
public protocol ServerProfileStore: Sendable {
    func loadProfiles() -> [ServerProfile]
    func saveProfiles(_ profiles: [ServerProfile])
    func loadActiveServerId() -> UUID?
    func saveActiveServerId(_ id: UUID?)
}

/// In-memory `ServerProfileStore` for tests and previews.
public final class InMemoryServerProfileStore: ServerProfileStore, @unchecked Sendable {
    private let lock = NSLock()
    private var profiles: [ServerProfile]
    private var activeId: UUID?

    public init(profiles: [ServerProfile] = [], activeId: UUID? = nil) {
        self.profiles = profiles
        self.activeId = activeId
    }

    public func loadProfiles() -> [ServerProfile] {
        lock.lock()
        defer { lock.unlock() }
        return profiles
    }

    public func saveProfiles(_ profiles: [ServerProfile]) {
        lock.lock()
        defer { lock.unlock() }
        self.profiles = profiles
    }

    public func loadActiveServerId() -> UUID? {
        lock.lock()
        defer { lock.unlock() }
        return activeId
    }

    public func saveActiveServerId(_ id: UUID?) {
        lock.lock()
        defer { lock.unlock() }
        self.activeId = id
    }
}

/// `UserDefaults`-backed server profile list (never stores tokens).
public final class UserDefaultsServerProfileStore: ServerProfileStore, @unchecked Sendable {
    private let defaults: UserDefaults
    private let profilesKey: String
    private let activeIdKey: String

    public init(
        suiteName: String? = nil,
        profilesKey: String = "looper.ios.server_profiles",
        activeIdKey: String = "looper.ios.active_server_id"
    ) {
        self.defaults = suiteName.flatMap { UserDefaults(suiteName: $0) } ?? .standard
        self.profilesKey = profilesKey
        self.activeIdKey = activeIdKey
    }

    public func loadProfiles() -> [ServerProfile] {
        guard let data = defaults.data(forKey: profilesKey) else { return [] }
        return (try? JSONDecoder().decode([ServerProfile].self, from: data)) ?? []
    }

    public func saveProfiles(_ profiles: [ServerProfile]) {
        if let data = try? JSONEncoder().encode(profiles) {
            defaults.set(data, forKey: profilesKey)
        }
    }

    public func loadActiveServerId() -> UUID? {
        guard let raw = defaults.string(forKey: activeIdKey) else { return nil }
        return UUID(uuidString: raw)
    }

    public func saveActiveServerId(_ id: UUID?) {
        if let id {
            defaults.set(id.uuidString, forKey: activeIdKey)
        } else {
            defaults.removeObject(forKey: activeIdKey)
        }
    }
}

/// Validation errors when pairing via a direct device token (`looper_dev_...`).
public enum DirectTokenError: Error, LocalizedError, Sendable, Equatable {
    case emptyToken
    case invalidPrefix

    public var errorDescription: String? {
        switch self {
        case .emptyToken:
            return "Please enter a device token."
        case .invalidPrefix:
            return "Device token must start with 'looper_dev_'."
        }
    }
}

/// `@MainActor @Observable` state coordinator for Looper iOS.
@MainActor
@Observable
public final class LooperStore {
    public typealias ClientFactory = @Sendable (ServerProfile?, any TokenStore) -> any LooperClientProtocol

    public var servers: [ServerProfile]
    public var activeServerId: UUID?
    public var selectedTab: AppTab = .managerChat

    public var highlightedGateId: String?
    public var highlightedClientRequestId: String?
    public var highlightedTaskId: String?
    public var pendingIncomingPairingURI: PairingURI?

    public var connectionState: ConnectionState = .disconnected
    public var snapshot: BootstrapSnapshot?
    public var messages: [ChatTurnItem] = []
    public var isSendingMessage: Bool = false
    public var activeTurnMessageId: String?
    public var lastEventId: String?
    public var isRefreshing: Bool = false
    public var lastErrorMessage: String?
    public var chatSessionId: String = "mobile-main"
    public var pendingPushRegistration: PushTokenRegistration?
    public private(set) var resolvedEndpointByServerId: [UUID: URL] = [:]

    private let tokenStore: any TokenStore
    private let profileStore: any ServerProfileStore
    private let clientFactory: ClientFactory
    private var eventStreamTask: Task<Void, Never>?

    public var activeServer: ServerProfile? {
        guard let activeServerId else { return servers.first }
        return servers.first(where: { $0.id == activeServerId })
    }

    public var activeEndpointURL: URL? {
        guard let server = activeServer else { return nil }
        return resolvedEndpointByServerId[server.id] ?? server.baseURL
    }

    public var isUsingFallbackEndpoint: Bool {
        guard let server = activeServer, let resolved = resolvedEndpointByServerId[server.id] else {
            return false
        }
        return resolved != server.baseURL
    }

    public var inboxBadgeCount: Int {
        snapshot?.totalInboxCount ?? 0
    }

    public init(
        tokenStore: any TokenStore,
        profileStore: any ServerProfileStore = UserDefaultsServerProfileStore(),
        clientFactory: @escaping ClientFactory = { profile, store in
            LooperAPIClient(profile: profile, tokenStore: store)
        }
    ) {
        self.tokenStore = tokenStore
        self.profileStore = profileStore
        self.clientFactory = clientFactory
        let loaded = profileStore.loadProfiles()
        self.servers = loaded
        if let savedActive = profileStore.loadActiveServerId(),
           loaded.contains(where: { $0.id == savedActive }) {
            self.activeServerId = savedActive
        } else {
            self.activeServerId = loaded.first?.id
        }
    }

    // MARK: - Pairing & Multi-Server Management

    /// Parses an incoming `looper://pair?...` deep link from `.onOpenURL` and stages it
    /// for one-tap operator confirmation in the UI.
    @discardableResult
    public func handleIncomingURL(_ url: URL) throws -> PairingURI {
        let parsed = try PairingURI.parse(url: url)
        pendingIncomingPairingURI = parsed
        return parsed
    }

    @discardableResult
    public func pairServer(
        uri: PairingURI,
        deviceName: String,
        osVersion: String = "",
        appVersion: String = ""
    ) async throws -> ServerProfile {
        let client = clientFactory(nil, tokenStore)
        let exchangeRequest = PairExchangeRequest(
            code: uri.code,
            deviceName: deviceName,
            platform: "ios",
            osVersion: osVersion,
            appVersion: appVersion
        )
        let response = try await client.exchangePairingCode(
            baseURL: uri.serverURL,
            request: exchangeRequest
        )

        let displayName = uri.suggestedName
            ?? response.serverName
            ?? uri.serverURL.host
            ?? "Looper"

        let profile = try ServerProfile(
            name: displayName,
            baseURL: uri.serverURL,
            deviceId: response.deviceId,
            scope: response.scope
        )
        try tokenStore.save(token: response.deviceToken, forKey: profile.tokenKey)

        // Replace any stale profile with the same deviceId or append as new.
        servers.removeAll { $0.deviceId == profile.deviceId }
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = profile.baseURL
        pendingIncomingPairingURI = nil
        persistProfiles()

        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
        return profile
    }

    /// Direct Device Token connection mode: validates the URL (HTTPS remote / localhost dev) and
    /// `looper_dev_` token via `GET /api/mobile/bootstrap`, saves credentials, and activates immediately.
    @discardableResult
    public func connectWithDirectToken(
        serverURL: URL,
        deviceToken: String,
        suggestedName: String? = nil,
        alternateURLs: [URL] = []
    ) async throws -> ServerProfile {
        let normalizedURL = try ServerProfile.validateAndNormalizeURL(serverURL)
        let trimmedToken = deviceToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw DirectTokenError.emptyToken
        }
        guard trimmedToken.hasPrefix("looper_dev_") else {
            throw DirectTokenError.invalidPrefix
        }

        let client = clientFactory(nil, tokenStore)
        let verifiedSnapshot = try await client.fetchBootstrap(at: normalizedURL, bearerToken: trimmedToken)

        let derivedDeviceId: String
        if let serverDeviceId = verifiedSnapshot.deviceId?.trimmingCharacters(in: .whitespacesAndNewlines),
           !serverDeviceId.isEmpty {
            derivedDeviceId = serverDeviceId
        } else {
            let suffix = String(trimmedToken.dropFirst("looper_dev_".count).prefix(12))
            derivedDeviceId = "dev-\(suffix.isEmpty ? UUID().uuidString.prefix(12).lowercased() : suffix)"
        }

        let trimmedSuggested = suggestedName?.trimmingCharacters(in: .whitespacesAndNewlines)
        let displayName = (trimmedSuggested?.isEmpty == false ? trimmedSuggested : nil)
            ?? verifiedSnapshot.serverName
            ?? normalizedURL.host
            ?? "Looper"

        let profile = try ServerProfile(
            name: displayName,
            baseURL: normalizedURL,
            alternateURLs: alternateURLs,
            deviceId: derivedDeviceId,
            scope: verifiedSnapshot.deviceScope ?? .full
        )
        try tokenStore.save(token: trimmedToken, forKey: profile.tokenKey)

        servers.removeAll { $0.deviceId == profile.deviceId }
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = normalizedURL
        persistProfiles()

        snapshot = verifiedSnapshot
        if !verifiedSnapshot.eventSeq.isEmpty {
            lastEventId = verifiedSnapshot.eventSeq
        }
        connectionState = .connected
        lastErrorMessage = nil

        await flushPendingPushTokenIfNeeded()
        return profile
    }

    public func addAlternateURL(_ url: URL, to serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].addAlternateURL(url)
        persistProfiles()
    }

    public func removeAlternateURL(_ url: URL, from serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        servers[index].removeAlternateURL(url)
        if resolvedEndpointByServerId[serverId] == url {
            resolvedEndpointByServerId[serverId] = servers[index].baseURL
        }
        persistProfiles()
    }

    public func selectServer(_ serverId: UUID, refresh: Bool = true) async {
        guard servers.contains(where: { $0.id == serverId }) else { return }
        if activeServerId != serverId {
            stopEventStream()
            activeServerId = serverId
            persistProfiles()
            snapshot = nil
            messages = []
            lastEventId = nil
            lastErrorMessage = nil
        }
        if refresh {
            await refreshBootstrap()
            await flushPendingPushTokenIfNeeded()
        }
    }

    public func disconnectActiveServer() async {
        guard let server = activeServer else { return }
        stopEventStream()
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        try? await client.disconnect()
        try? tokenStore.delete(forKey: server.tokenKey)

        servers.removeAll { $0.id == server.id }
        resolvedEndpointByServerId.removeValue(forKey: server.id)
        activeServerId = servers.first?.id
        persistProfiles()

        snapshot = nil
        messages = []
        lastEventId = nil
        lastErrorMessage = nil

        if activeServerId != nil {
            await refreshBootstrap()
        } else {
            connectionState = .disconnected
        }
    }

    // MARK: - Bootstrap, Foreground Resume & SSE Resync

    public func refreshBootstrap() async {
        guard let server = activeServer else {
            connectionState = .disconnected
            return
        }
        isRefreshing = true
        if connectionState == .disconnected {
            connectionState = .connecting
        }
        defer { isRefreshing = false }

        let client = clientFactory(server, tokenStore)
        do {
            let latest: BootstrapSnapshot
            if server.alternateURLs.isEmpty {
                latest = try await client.fetchBootstrap()
                resolvedEndpointByServerId[server.id] = server.baseURL
            } else {
                let resolved = try await client.resolveReachableEndpoint(for: server)
                latest = resolved.snapshot
                resolvedEndpointByServerId[server.id] = resolved.url
            }
            snapshot = latest
            if !latest.eventSeq.isEmpty {
                lastEventId = latest.eventSeq
            }
            if let serverScope = latest.deviceScope,
               let index = servers.firstIndex(where: { $0.id == server.id }),
               servers[index].scope != serverScope {
                servers[index].scope = serverScope
                persistProfiles()
            }
            connectionState = .connected
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            handleAPIError(error)
        } catch {
            let message = error.localizedDescription
            connectionState = .error(message)
            lastErrorMessage = message
        }
    }

    /// Invoked whenever `scenePhase` becomes `.active` so iOS foreground resumes
    /// immediately recover missed events after iOS background socket suspension.
    public func handleForegroundResume() async {
        guard activeServer != nil else { return }
        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
    }

    /// Starts watching server-level SSE events and automatically triggers `refreshBootstrap()`
    /// whenever the server emits `event: resync_required`.
    public func startEventStream() {
        stopEventStream()
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        let cursor = lastEventId
        eventStreamTask = Task { [weak self] in
            guard let self else { return }
            do {
                for try await output in client.streamServerEvents(lastEventId: cursor) {
                    if Task.isCancelled { break }
                    switch output {
                    case .resyncRequired:
                        await self.refreshBootstrap()
                    case .event(let event):
                        if let eventId = event.id, !eventId.isEmpty {
                            self.lastEventId = eventId
                        }
                    case .reconnecting(_, _, let trackedId):
                        if let trackedId {
                            self.lastEventId = trackedId
                        }
                    }
                }
            } catch let error as LooperAPIError {
                self.handleAPIError(error)
            } catch {
                // Background event stream terminated; next foreground resume refreshes state.
            }
        }
    }

    public func stopEventStream() {
        eventStreamTask?.cancel()
        eventStreamTask = nil
    }

    // MARK: - APNs Push & Cross-Instance Deep-Link Routing

    public func registerAPNsToken(_ hexToken: String, sandbox: Bool = false) async {
        let registration = PushTokenRegistration(
            pushProvider: sandbox ? .apnsSandbox : .apns,
            pushToken: hexToken
        )
        pendingPushRegistration = registration
        await flushPendingPushTokenIfNeeded()
    }

    /// Routes a tapped APNs notification into the matching paired Looper instance and target view.
    /// If `route.deviceId` matches another paired `ServerProfile`, switches `activeServerId` first.
    public func handlePushNotification(_ route: PushNotificationRoute) async {
        if let targetDeviceId = route.deviceId,
           let targetProfile = servers.first(where: { $0.deviceId == targetDeviceId }),
           targetProfile.id != activeServerId {
            await selectServer(targetProfile.id, refresh: true)
        } else if snapshot == nil, activeServer != nil {
            await refreshBootstrap()
        }

        // Clear stale highlights before applying the new route.
        highlightedGateId = nil
        highlightedClientRequestId = nil
        highlightedTaskId = nil

        switch route.destination {
        case .gate(let id):
            selectedTab = .inbox
            highlightedGateId = id
        case .clientRequest(let id):
            selectedTab = .inbox
            highlightedClientRequestId = id
        case .costHold(let taskId):
            selectedTab = .inbox
            highlightedTaskId = taskId
        case .task(let id):
            selectedTab = .workbench
            highlightedTaskId = id
        case .managerChat:
            selectedTab = .managerChat
        }
    }

    // MARK: - Unified Manager Chat

    public func sendMessage(
        text: String,
        attachments: [ChatAttachmentUpload] = [],
        language: String = "zh"
    ) async {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let server = activeServer else { return }

        if !server.scope.allowsWrites {
            lastErrorMessage = LooperAPIError.deviceReadOnly("").localizedDescription
            return
        }

        let userMessageId = "mob-\(UUID().uuidString.prefix(12).lowercased())"
        let userItem = ChatTurnItem(
            id: userMessageId,
            role: .user,
            content: trimmed,
            attachmentNames: attachments.map(\.filename)
        )
        let assistantId = "ast-\(UUID().uuidString.prefix(12).lowercased())"
        let assistantPlaceholder = ChatTurnItem(
            id: assistantId,
            role: .assistant,
            content: "",
            isStreaming: true,
            phaseLabel: "Thinking..."
        )

        messages.append(userItem)
        messages.append(assistantPlaceholder)
        isSendingMessage = true
        activeTurnMessageId = userMessageId
        lastErrorMessage = nil

        defer {
            isSendingMessage = false
            activeTurnMessageId = nil
            if let idx = messages.firstIndex(where: { $0.id == assistantId }) {
                messages[idx].isStreaming = false
                messages[idx].phaseLabel = nil
                messages[idx].activeTool = nil
                messages[idx].canStop = false
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let sent = try await client.sendManagerMessage(
                text: trimmed,
                sessionId: chatSessionId,
                messageId: userMessageId,
                attachments: attachments,
                language: language,
                delivery: nil
            )

            for try await event in client.streamManagerReply(correlationId: sent.correlationId) {
                guard let idx = messages.firstIndex(where: { $0.id == assistantId }) else { break }
                switch event {
                case .turnStarted(let canStop, _):
                    messages[idx].canStop = canStop
                case .phase(let label, _, let tool):
                    messages[idx].phaseLabel = label
                    if let tool {
                        messages[idx].activeTool = tool
                    }
                case .tool(let name, _):
                    messages[idx].activeTool = name
                case .delta(let deltaText):
                    messages[idx].content += deltaText
                    messages[idx].phaseLabel = nil
                case .final(let finalText, _):
                    if !finalText.isEmpty {
                        messages[idx].content = finalText
                    }
                    messages[idx].isStreaming = false
                    messages[idx].phaseLabel = nil
                    messages[idx].activeTool = nil
                    messages[idx].canStop = false
                case .resyncRequired:
                    await refreshBootstrap()
                case .heartbeat:
                    break
                }
            }
        } catch let error as LooperAPIError {
            handleAPIError(error)
            if let idx = messages.firstIndex(where: { $0.id == assistantId }), messages[idx].content.isEmpty {
                messages[idx].content = "Error: \(error.localizedDescription)"
            }
        } catch {
            lastErrorMessage = error.localizedDescription
            if let idx = messages.firstIndex(where: { $0.id == assistantId }), messages[idx].content.isEmpty {
                messages[idx].content = "Error: \(error.localizedDescription)"
            }
        }
    }

    public func stopCurrentTurn() async {
        guard let server = activeServer, let messageId = activeTurnMessageId else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            try await client.stopManagerTurn(messageId: messageId)
        } catch let error as LooperAPIError {
            handleAPIError(error)
        } catch {
            lastErrorMessage = error.localizedDescription
        }
    }

    // MARK: - Inbox Actions (Optimistic Update + Rollback)

    public func replyToGate(
        _ gate: GateItem,
        text: String,
        agendaItem: String? = nil,
        option: String? = nil
    ) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingGates.filter { $0.id != gate.id }
            snapshot = copySnapshot(current, pendingGates: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.replyGate(
                taskId: gate.taskId,
                gate: gate.step,
                text: text,
                agendaItem: agendaItem,
                option: option
            )
            if highlightedGateId == gate.id {
                highlightedGateId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    public func confirmClientRequest(_ request: ClientConfirmRequest) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingClientRequests.filter { $0.requestId != request.requestId }
            snapshot = copySnapshot(current, pendingClientRequests: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.confirmClientRequest(requestId: request.requestId)
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    public func declineClientRequest(_ request: ClientConfirmRequest, reason: String? = nil) async {
        guard let server = activeServer else { return }
        let previousSnapshot = snapshot

        if let current = snapshot {
            let remaining = current.pendingClientRequests.filter { $0.requestId != request.requestId }
            snapshot = copySnapshot(current, pendingClientRequests: remaining)
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            _ = try await client.declineClientRequest(requestId: request.requestId, reason: reason)
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    // MARK: - Private Helpers

    private func effectiveProfile(for server: ServerProfile) -> ServerProfile {
        guard let resolved = resolvedEndpointByServerId[server.id],
              resolved != server.baseURL,
              let adjusted = try? server.usingEndpoint(resolved) else {
            return server
        }
        return adjusted
    }

    private func flushPendingPushTokenIfNeeded() async {
        guard let registration = pendingPushRegistration, let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        try? await client.registerPushToken(registration)
    }

    private func persistProfiles() {
        profileStore.saveProfiles(servers)
        profileStore.saveActiveServerId(activeServerId)
    }

    private func handleAPIError(_ error: LooperAPIError) {
        lastErrorMessage = error.localizedDescription
        switch error {
        case .unauthorized, .missingToken:
            connectionState = .reauthRequired(error.localizedDescription)
        case .httpsRequired(let message):
            connectionState = .error(message.isEmpty ? error.localizedDescription : message)
        default:
            if connectionState != .connected {
                connectionState = .error(error.localizedDescription)
            }
        }
    }

    private func copySnapshot(
        _ base: BootstrapSnapshot,
        pendingGates: [GateItem]? = nil,
        pendingClientRequests: [ClientConfirmRequest]? = nil
    ) -> BootstrapSnapshot {
        BootstrapSnapshot(
            serverVersion: base.serverVersion,
            serverName: base.serverName,
            eventSeq: base.eventSeq,
            activeTasks: base.activeTasks,
            pendingGates: pendingGates ?? base.pendingGates,
            pendingClientRequests: pendingClientRequests ?? base.pendingClientRequests,
            unreadAttention: base.unreadAttention,
            managersCount: base.managersCount,
            routingMode: base.routingMode,
            deviceScope: base.deviceScope,
            health: base.health
        )
    }
}
