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
    case hostOffline(slug: String?, message: String)
    case reauthRequired(String)
    case error(String)

    public var isHostOffline: Bool {
        if case .hostOffline = self {
            return true
        }
        return false
    }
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
    public var serverHealth: ServerHealthSummary?
    public var messages: [ChatTurnItem] = []
    public var isSendingMessage: Bool = false
    public var isLoadingHistory: Bool = false
    public var activeTurnMessageId: String?
    public var lastEventId: String?
    public var isRefreshing: Bool = false
    public var lastErrorMessage: String?
    public var chatSessionId: String = "mobile-main"
    public var pendingPushRegistration: PushTokenRegistration?
    public private(set) var resolvedEndpointByServerId: [UUID: URL] = [:]
    public private(set) var currentNetworkInterface: NetworkInterfaceClass

    private let tokenStore: any TokenStore
    private let profileStore: any ServerProfileStore
    private let networkMonitor: any NetworkPathMonitoring
    private let clientFactory: ClientFactory
    private let activityDebounceNanoseconds: UInt64
    private var eventStreamTask: Task<Void, Never>?
    private var networkMonitorTask: Task<Void, Never>?
    private var activityRefreshTask: Task<Void, Never>?
    private var sendMessageTask: Task<Void, Never>?
    private var inflightBootstrap: (token: UUID, serverId: UUID, task: Task<Void, Never>)?
    private var loadedHistorySessionKey: String?

    public var activeServer: ServerProfile? {
        guard let activeServerId else { return servers.first }
        return servers.first(where: { $0.id == activeServerId })
    }

    public var activeEndpoint: ServerEndpoint? {
        guard let server = activeServer else { return nil }
        if let resolved = resolvedEndpointByServerId[server.id],
           let match = server.endpoint(for: resolved) {
            return match
        }
        return server.endpoints.first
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

    /// Human-readable label describing the active transport path:
    /// `"Direct LAN"`, `"LAN HTTP"`, `"Direct HTTPS"`, `"Relay"`, or `"Host Offline"`.
    public var activeTransportLabel: String {
        if case .hostOffline = connectionState {
            return "Host Offline"
        }
        guard let endpoint = activeEndpoint else {
            return "Disconnected"
        }
        return endpoint.transportLabel
    }

    /// True when the active connection is using plaintext HTTP over a private LAN address.
    public var isUsingPlaintextLAN: Bool {
        guard !connectionState.isHostOffline else { return false }
        return activeEndpoint?.isPlaintextLAN == true
    }

    /// First 12 hex characters of the active endpoint's pinned SHA-256 certificate digest, if any.
    public var activePinnedFingerprintPrefix: String? {
        activeEndpoint?.fingerprintPrefix
    }

    public var inboxBadgeCount: Int {
        snapshot?.totalInboxCount ?? 0
    }

    public var canStopActiveTurn: Bool {
        guard isSendingMessage, activeTurnMessageId != nil else { return false }
        return messages.last(where: { $0.role == .assistant && $0.isStreaming })?.canStop ?? false
    }

    public init(
        tokenStore: any TokenStore,
        profileStore: any ServerProfileStore = UserDefaultsServerProfileStore(),
        networkMonitor: (any NetworkPathMonitoring)? = nil,
        activityDebounceNanoseconds: UInt64 = 450_000_000,
        clientFactory: @escaping ClientFactory = { profile, store in
            LooperAPIClient(profile: profile, tokenStore: store)
        }
    ) {
        self.tokenStore = tokenStore
        self.profileStore = profileStore
        #if canImport(Network)
        let resolvedMonitor: any NetworkPathMonitoring = networkMonitor ?? NWPathMonitorAdapter()
        #else
        let resolvedMonitor: any NetworkPathMonitoring = networkMonitor ?? StubNetworkPathMonitor(initialInterface: .wifi)
        #endif
        self.networkMonitor = resolvedMonitor
        self.currentNetworkInterface = resolvedMonitor.currentInterface
        self.activityDebounceNanoseconds = activityDebounceNanoseconds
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

        let candidates = ConnectionManager.orderedEndpoints(
            from: uri.endpoints,
            network: currentNetworkInterface
        )
        var exchangeResult: (endpoint: ServerEndpoint, response: PairExchangeResponse)?
        var lastError: (any Error)?

        for candidate in candidates {
            do {
                let response = try await client.exchangePairingCode(
                    baseURL: candidate.url,
                    request: exchangeRequest,
                    pinnedCertSHA256: candidate.pinnedCertSHA256
                )
                exchangeResult = (candidate, response)
                break
            } catch let apiError as LooperAPIError {
                if apiError.isAuthOrPolicyError {
                    throw apiError
                }
                if apiError.isRetryableEndpointError {
                    lastError = apiError
                    continue
                }
                throw apiError
            } catch {
                lastError = error
                continue
            }
        }

        guard let (pairedEndpoint, response) = exchangeResult else {
            throw lastError ?? LooperAPIError.networkError("Unable to reach any pairing endpoint.")
        }

        let displayName = uri.suggestedName
            ?? response.serverName
            ?? uri.serverURL.host
            ?? "Looper"

        let profile = try ServerProfile(
            name: displayName,
            endpoints: uri.endpoints,
            deviceId: response.deviceId,
            scope: response.scope
        )
        try tokenStore.save(token: response.deviceToken, forKey: profile.tokenKey)

        resetActiveSessionState()
        removeStaleProfiles(matchingDeviceId: profile.deviceId, keeping: profile.id)
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = pairedEndpoint.url
        pendingIncomingPairingURI = nil
        persistProfiles()

        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
        if activeServerId == profile.id && connectionState == .connected {
            startEventStream()
        }
        return profile
    }

    /// Direct Device Token connection mode: validates the URL (HTTPS remote or direct private LAN) and
    /// `looper_dev_` token via `GET /api/mobile/bootstrap`, saves credentials, and activates immediately.
    @discardableResult
    public func connectWithDirectToken(
        serverURL: URL,
        deviceToken: String,
        suggestedName: String? = nil,
        alternateURLs: [URL] = [],
        pinnedCertSHA256: String? = nil,
        endpointKind: EndpointKind? = nil
    ) async throws -> ServerProfile {
        let normalizedURL = try ServerProfile.validateAndNormalizeURL(serverURL)
        let primaryEndpoint = try ServerEndpoint(
            url: normalizedURL,
            kind: endpointKind,
            pinnedCertSHA256: pinnedCertSHA256
        )
        let trimmedToken = deviceToken.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            throw DirectTokenError.emptyToken
        }
        guard trimmedToken.hasPrefix("looper_dev_") else {
            throw DirectTokenError.invalidPrefix
        }

        let client = clientFactory(nil, tokenStore)
        let verifiedSnapshot = try await client.fetchBootstrap(
            at: primaryEndpoint.url,
            bearerToken: trimmedToken,
            pinnedCertSHA256: primaryEndpoint.pinnedCertSHA256,
            timeout: nil
        )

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

        let hasDirectLAN = primaryEndpoint.kind == .directLAN
            || alternateURLs.contains { ServerProfile.isDirectLANHost($0.host ?? "") }
        var builtEndpoints: [ServerEndpoint] = [primaryEndpoint]
        for alt in alternateURLs {
            let normalizedAlt = try ServerProfile.validateAndNormalizeURL(alt)
            let altKind = ServerEndpoint.inferKind(for: normalizedAlt, hasDirectLANPeer: hasDirectLAN)
            let ep = try ServerEndpoint(url: normalizedAlt, kind: altKind)
            if !builtEndpoints.contains(where: { $0.url == ep.url }) {
                builtEndpoints.append(ep)
            }
        }

        let profile = try ServerProfile(
            name: displayName,
            endpoints: builtEndpoints,
            deviceId: derivedDeviceId,
            scope: verifiedSnapshot.deviceScope ?? .full
        )
        try tokenStore.save(token: trimmedToken, forKey: profile.tokenKey)

        resetActiveSessionState()
        removeStaleProfiles(matchingDeviceId: profile.deviceId, keeping: profile.id)
        servers.append(profile)
        activeServerId = profile.id
        resolvedEndpointByServerId[profile.id] = primaryEndpoint.url
        persistProfiles()

        snapshot = verifiedSnapshot
        if !verifiedSnapshot.eventSeq.isEmpty {
            lastEventId = verifiedSnapshot.eventSeq
        }
        connectionState = .connected
        lastErrorMessage = nil

        await flushPendingPushTokenIfNeeded()
        if activeServerId == profile.id {
            startEventStream()
        }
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

    public func addEndpoint(_ endpoint: ServerEndpoint, to serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].addEndpoint(endpoint)
        persistProfiles()
    }

    public func removeEndpoint(url: URL, from serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        servers[index].removeEndpoint(url: url)
        if resolvedEndpointByServerId[serverId] == url {
            resolvedEndpointByServerId[serverId] = servers[index].baseURL
        }
        persistProfiles()
    }

    public func updateEndpoint(_ endpoint: ServerEndpoint, in serverId: UUID) throws {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        try servers[index].updateEndpoint(endpoint)
        persistProfiles()
    }

    public func moveEndpoints(fromOffsets source: IndexSet, toOffset destination: Int, in serverId: UUID) {
        guard let index = servers.firstIndex(where: { $0.id == serverId }) else { return }
        servers[index].moveEndpoints(fromOffsets: source, toOffset: destination)
        persistProfiles()
    }

    public func selectServer(_ serverId: UUID, refresh: Bool = true) async {
        guard servers.contains(where: { $0.id == serverId }) else { return }
        let didChange = activeServerId != serverId
        if didChange {
            resetActiveSessionState()
            activeServerId = serverId
            persistProfiles()
        }
        if refresh {
            await refreshBootstrap()
            await flushPendingPushTokenIfNeeded()
            if activeServerId == serverId && connectionState == .connected {
                startEventStream()
            }
        } else if didChange && activeServerId == serverId {
            startEventStream()
        }
    }

    public func disconnectActiveServer() async {
        guard let server = activeServer else { return }
        resetActiveSessionState()
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        try? await client.disconnect()
        try? tokenStore.delete(forKey: server.tokenKey)

        servers.removeAll { $0.id == server.id }
        resolvedEndpointByServerId.removeValue(forKey: server.id)
        activeServerId = servers.first?.id
        persistProfiles()

        if let nextServerId = activeServerId {
            await refreshBootstrap()
            if activeServerId == nextServerId && connectionState == .connected {
                startEventStream()
            }
        } else {
            connectionState = .disconnected
        }
    }

    // MARK: - Bootstrap, Health, Task Detail, Foreground Resume & SSE Resync

    public func refreshBootstrap() async {
        guard let server = activeServer else {
            connectionState = .disconnected
            return
        }
        if let inflight = inflightBootstrap, inflight.serverId == server.id {
            await inflight.task.value
            return
        }

        inflightBootstrap?.task.cancel()
        let runToken = UUID()
        let task = Task { [weak self] in
            guard let self else { return }
            await self.performRefreshBootstrap(for: server)
        }
        inflightBootstrap = (token: runToken, serverId: server.id, task: task)
        await task.value
        if inflightBootstrap?.token == runToken {
            inflightBootstrap = nil
        }
    }

    private func performRefreshBootstrap(for server: ServerProfile) async {
        guard activeServerId == server.id else { return }
        isRefreshing = true
        if connectionState == .disconnected {
            connectionState = .connecting
        }
        defer {
            if activeServerId == server.id {
                isRefreshing = false
            }
        }

        let client = clientFactory(server, tokenStore)
        do {
            let latest: BootstrapSnapshot
            let resolvedURL: URL
            if server.endpoints.count <= 1 {
                latest = try await client.fetchBootstrap()
                resolvedURL = server.baseURL
            } else {
                let resolved = try await client.resolveReachableEndpoint(
                    for: server,
                    networkInterface: currentNetworkInterface
                )
                latest = resolved.snapshot
                resolvedURL = resolved.endpoint.url
            }
            guard activeServerId == server.id else { return }
            resolvedEndpointByServerId[server.id] = resolvedURL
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
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            let message = error.localizedDescription
            connectionState = .error(message)
            lastErrorMessage = message
        }
    }

    public func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        guard let server = activeServer else {
            throw LooperAPIError.missingToken
        }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let detail = try await client.fetchTaskDetail(taskId: taskId)
            return detail
        } catch let error as LooperAPIError {
            if activeServerId == server.id {
                handleAPIError(error)
            }
            throw error
        }
    }

    public func refreshHealth() async {
        guard let server = activeServer else { return }
        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let health = try await client.fetchHealth()
            guard activeServerId == server.id else { return }
            serverHealth = health
        } catch let error as LooperAPIError {
            if activeServerId == server.id && error.isFatalAuthError {
                handleAPIError(error)
            }
        } catch {
            // Non-fatal health probe failure; preserve existing connection state.
        }
    }

    /// Starts observing network interface transitions (e.g. Cellular 5G -> Wi-Fi) via `NWPathMonitor`.
    /// When the interface changes, automatically re-probes with direct-first routing and seamlessly
    /// reconnects SSE while preserving `deviceId`, Keychain token, and `lastEventId`.
    public func startNetworkMonitoring() {
        guard networkMonitorTask == nil else { return }
        let monitor = networkMonitor
        networkMonitorTask = Task { [weak self] in
            var hasSeenFirst = false
            for await newInterface in monitor.pathUpdates() {
                if Task.isCancelled { break }
                guard let self else { break }
                let previous = self.currentNetworkInterface
                self.currentNetworkInterface = newInterface
                if !hasSeenFirst {
                    hasSeenFirst = true
                    if newInterface == previous {
                        continue
                    }
                } else if newInterface == previous {
                    continue
                }
                guard newInterface != .offline, self.activeServer != nil else {
                    continue
                }
                await self.reprobeAfterNetworkChange()
            }
        }
    }

    public func stopNetworkMonitoring() {
        networkMonitorTask?.cancel()
        networkMonitorTask = nil
    }

    private func reprobeAfterNetworkChange() async {
        guard let server = activeServer else { return }
        let previousEndpoint = resolvedEndpointByServerId[server.id] ?? server.baseURL
        let wasConnected = connectionState == .connected
        await refreshBootstrap()
        guard activeServerId == server.id, connectionState == .connected else { return }
        let currentEndpoint = resolvedEndpointByServerId[server.id] ?? server.baseURL
        // Seamlessly restart SSE on the newly selected endpoint while keeping `lastEventId`.
        if currentEndpoint != previousEndpoint || !wasConnected || eventStreamTask == nil {
            startEventStream()
        }
    }

    /// Invoked whenever `scenePhase` becomes `.active` so iOS foreground resumes
    /// immediately recover missed events after iOS background socket suspension.
    public func handleForegroundResume() async {
        guard activeServer != nil else { return }
        await refreshBootstrap()
        await flushPendingPushTokenIfNeeded()
    }

    /// Starts watching server-level SSE events, debouncing `activity` refreshes and automatically
    /// restarting the stream with the updated `lastEventId` after `event: resync_required`.
    public func startEventStream() {
        stopEventStream()
        guard let initialServer = activeServer else { return }
        let serverId = initialServer.id

        eventStreamTask = Task { [weak self] in
            guard let self else { return }
            var consecutiveStaleResyncs = 0

            while !Task.isCancelled && self.activeServerId == serverId {
                guard let currentServer = self.servers.first(where: { $0.id == serverId }) else {
                    break
                }
                let client = self.clientFactory(self.effectiveProfile(for: currentServer), self.tokenStore)
                let cursorBeforeStream = self.lastEventId
                var didReceiveResync = false
                var didReceiveEvent = false

                do {
                    for try await output in client.streamServerEvents(lastEventId: cursorBeforeStream) {
                        if Task.isCancelled || self.activeServerId != serverId { break }
                        switch output {
                        case .resyncRequired:
                            didReceiveResync = true
                            self.activityRefreshTask?.cancel()
                            self.activityRefreshTask = nil
                            await self.refreshBootstrap()
                        case .event(let event):
                            didReceiveEvent = true
                            consecutiveStaleResyncs = 0
                            if let eventId = event.id, !eventId.isEmpty {
                                self.lastEventId = eventId
                            }
                            if event.event == "activity" {
                                self.scheduleActivityRefresh(for: serverId)
                            }
                        case .reconnecting(_, _, let trackedId):
                            if let trackedId, !trackedId.isEmpty {
                                self.lastEventId = trackedId
                            }
                        }
                        if didReceiveResync {
                            break
                        }
                    }
                } catch let error as LooperAPIError where error.isTunnelOffline {
                    if self.activeServerId == serverId {
                        if currentServer.endpoints.count > 1 {
                            await self.refreshBootstrap()
                            if !Task.isCancelled,
                               self.activeServerId == serverId,
                               self.connectionState == .connected {
                                continue
                            }
                        } else {
                            self.handleAPIError(error)
                        }
                    }
                    break
                } catch let error as LooperAPIError {
                    if self.activeServerId == serverId {
                        self.handleAPIError(error)
                    }
                    break
                } catch {
                    // Background event stream terminated; next foreground resume refreshes state.
                    break
                }

                guard didReceiveResync,
                      !Task.isCancelled,
                      self.activeServerId == serverId,
                      self.connectionState == .connected else {
                    break
                }

                // If resync did not advance `lastEventId` and no events arrived, throttle retries
                // to avoid tight-looping against a server repeatedly signaling resync_required.
                if !didReceiveEvent && self.lastEventId == cursorBeforeStream {
                    consecutiveStaleResyncs += 1
                    let delayNs = min(UInt64(consecutiveStaleResyncs) * 500_000_000, 5_000_000_000)
                    do {
                        try await Task.sleep(nanoseconds: delayNs)
                    } catch {
                        break
                    }
                } else {
                    consecutiveStaleResyncs = 0
                }
            }
        }
    }

    public func stopEventStream() {
        eventStreamTask?.cancel()
        eventStreamTask = nil
        activityRefreshTask?.cancel()
        activityRefreshTask = nil
    }

    private func scheduleActivityRefresh(for serverId: UUID) {
        activityRefreshTask?.cancel()
        let debounceNs = activityDebounceNanoseconds
        activityRefreshTask = Task { [weak self] in
            if debounceNs > 0 {
                do {
                    try await Task.sleep(nanoseconds: debounceNs)
                } catch {
                    return
                }
            }
            guard let self, !Task.isCancelled, self.activeServerId == serverId else { return }
            await self.refreshBootstrap()
        }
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

    public func loadChatHistoryIfNeeded(limit: Int = 50, force: Bool = false) async {
        guard let server = activeServer else { return }
        let sessionId = chatSessionId
        let historyKey = "\(server.id.uuidString):\(sessionId)"
        if !force && (loadedHistorySessionKey == historyKey || !messages.isEmpty) {
            return
        }

        isLoadingHistory = true
        defer {
            if activeServerId == server.id {
                isLoadingHistory = false
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let response = try await client.fetchChatHistory(sessionId: sessionId, limit: limit)
            guard activeServerId == server.id, chatSessionId == sessionId else { return }
            loadedHistorySessionKey = historyKey
            if messages.isEmpty {
                let fractionalFormatter = ISO8601DateFormatter()
                fractionalFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
                let standardFormatter = ISO8601DateFormatter()
                messages = response.messages.map { item in
                    let role = ChatRole(rawValue: item.role) ?? .assistant
                    let date = fractionalFormatter.date(from: item.createdAt)
                        ?? standardFormatter.date(from: item.createdAt)
                        ?? Date()
                    return ChatTurnItem(
                        id: item.messageId,
                        role: role,
                        content: item.content,
                        createdAt: date
                    )
                }
            }
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            lastErrorMessage = error.localizedDescription
        }
    }

    public func startNewConversation() {
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        activeTurnMessageId = nil
        messages.removeAll()
        chatSessionId = "mobile-\(UUID().uuidString.prefix(8).lowercased())"
        if let server = activeServer {
            loadedHistorySessionKey = "\(server.id.uuidString):\(chatSessionId)"
        } else {
            loadedHistorySessionKey = nil
        }
    }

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

        sendMessageTask?.cancel()
        let task = Task { [weak self] in
            guard let self else { return }
            await self.performSendMessage(
                server: server,
                trimmed: trimmed,
                attachments: attachments,
                language: language
            )
        }
        sendMessageTask = task
        await task.value
    }

    private func performSendMessage(
        server: ServerProfile,
        trimmed: String,
        attachments: [ChatAttachmentUpload],
        language: String
    ) async {
        guard activeServerId == server.id else { return }

        let sessionId = chatSessionId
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
            if activeServerId == server.id {
                isSendingMessage = false
                activeTurnMessageId = nil
                if let idx = messages.firstIndex(where: { $0.id == assistantId }) {
                    messages[idx].isStreaming = false
                    messages[idx].phaseLabel = nil
                    messages[idx].activeTool = nil
                    messages[idx].canStop = false
                }
            }
        }

        let client = clientFactory(effectiveProfile(for: server), tokenStore)
        do {
            let sent = try await client.sendManagerMessage(
                text: trimmed,
                sessionId: sessionId,
                messageId: userMessageId,
                attachments: attachments,
                language: language,
                delivery: nil
            )
            guard !Task.isCancelled, activeServerId == server.id else { return }

            for try await event in client.streamManagerReply(correlationId: sent.correlationId) {
                if Task.isCancelled || activeServerId != server.id { break }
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
        } catch is CancellationError {
            return
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            handleAPIError(error)
            if let idx = messages.firstIndex(where: { $0.id == assistantId }), messages[idx].content.isEmpty {
                messages[idx].content = "Error: \(error.localizedDescription)"
            }
        } catch {
            guard activeServerId == server.id else { return }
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
            guard activeServerId == server.id else { return }
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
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
            guard activeServerId == server.id else { return }
            if highlightedGateId == gate.id {
                highlightedGateId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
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
            guard activeServerId == server.id else { return }
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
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
            guard activeServerId == server.id else { return }
            if highlightedClientRequestId == request.requestId {
                highlightedClientRequestId = nil
            }
            lastErrorMessage = nil
        } catch let error as LooperAPIError {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            handleAPIError(error)
        } catch {
            guard activeServerId == server.id else { return }
            snapshot = previousSnapshot
            lastErrorMessage = error.localizedDescription
        }
    }

    // MARK: - Private Helpers

    private func resetActiveSessionState() {
        stopEventStream()
        inflightBootstrap?.task.cancel()
        inflightBootstrap = nil
        sendMessageTask?.cancel()
        sendMessageTask = nil
        isSendingMessage = false
        activeTurnMessageId = nil
        isRefreshing = false
        isLoadingHistory = false
        loadedHistorySessionKey = nil
        snapshot = nil
        serverHealth = nil
        messages = []
        lastEventId = nil
        lastErrorMessage = nil
        highlightedGateId = nil
        highlightedClientRequestId = nil
        highlightedTaskId = nil
    }

    private func removeStaleProfiles(matchingDeviceId deviceId: String, keeping keepId: UUID) {
        let stale = servers.filter { $0.deviceId == deviceId && $0.id != keepId }
        for old in stale {
            try? tokenStore.delete(forKey: old.tokenKey)
            resolvedEndpointByServerId.removeValue(forKey: old.id)
        }
        servers.removeAll { $0.deviceId == deviceId && $0.id != keepId }
    }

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
        switch error {
        case .unauthorized, .missingToken:
            lastErrorMessage = error.localizedDescription
            connectionState = .reauthRequired(error.localizedDescription)
        case .tunnelOffline(let slug):
            // Relay reports host offline: never clear tokens or force re-pairing.
            lastErrorMessage = nil
            connectionState = .hostOffline(slug: slug, message: error.localizedDescription)
        case .httpsRequired(let message):
            lastErrorMessage = error.localizedDescription
            connectionState = .error(message.isEmpty ? error.localizedDescription : message)
        default:
            lastErrorMessage = error.localizedDescription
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
            deviceId: base.deviceId,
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
