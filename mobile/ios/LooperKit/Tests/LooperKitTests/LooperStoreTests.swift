import Foundation
import Testing
@testable import LooperKit

/// Deterministic stub client for testing `LooperStore` state transitions.
final class StubLooperClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()

    let deviceId: String
    var bootstrapResult: Result<BootstrapSnapshot, any Error>
    var scriptedBootstrapResults: [Result<BootstrapSnapshot, any Error>]?
    var resolvedEndpointResult: Result<(url: URL, snapshot: BootstrapSnapshot), any Error>?
    var replyGateError: (any Error)?
    var confirmRequestError: (any Error)?
    var streamedReplyEvents: [ManagerReplyEvent]
    var serverStreamOutputs: [SSEStreamOutput]
    var scriptedServerStreams: [[SSEStreamOutput]]?
    var chatHistoryResponse: ChatHistoryResponse = ChatHistoryResponse(messages: [], hasMore: false, nextBefore: nil)
    var healthResponse: ServerHealthSummary = ServerHealthSummary(status: "ok", version: "0.18.0")
    var bootstrapDelayNanoseconds: UInt64 = 0
    var replyGateDelayNanoseconds: UInt64 = 0

    private(set) var bootstrapCallCount = 0
    private(set) var directBootstrapCalls: [(url: URL, token: String)] = []
    private(set) var replyGateCalls: [(taskId: String, gate: String, text: String)] = []
    private(set) var confirmedRequestIds: [String] = []
    private(set) var registeredPushTokens: [PushTokenRegistration] = []
    private(set) var streamStartCursors: [String?] = []
    private(set) var chatHistoryCallCount = 0
    private(set) var healthCallCount = 0
    private(set) var disconnected = false

    init(
        deviceId: String,
        bootstrapSnapshot: BootstrapSnapshot,
        streamedReplyEvents: [ManagerReplyEvent] = [],
        serverStreamOutputs: [SSEStreamOutput] = []
    ) {
        self.deviceId = deviceId
        self.bootstrapResult = .success(bootstrapSnapshot)
        self.streamedReplyEvents = streamedReplyEvents
        self.serverStreamOutputs = serverStreamOutputs
    }

    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(
            deviceId: deviceId,
            deviceToken: "looper_dev_stubtoken",
            scope: .full,
            serverVersion: "0.18.0",
            serverName: "Stub Server"
        )
    }

    func fetchBootstrap() async throws -> BootstrapSnapshot {
        let delay = lock.withLock { bootstrapDelayNanoseconds }
        if delay > 0 {
            try await Task.sleep(nanoseconds: delay)
        }
        let result: Result<BootstrapSnapshot, any Error> = lock.withLock {
            bootstrapCallCount += 1
            if var queue = scriptedBootstrapResults, !queue.isEmpty {
                let next = queue.removeFirst()
                scriptedBootstrapResults = queue
                return next
            }
            return bootstrapResult
        }
        return try result.get()
    }

    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        let result = lock.withLock {
            bootstrapCallCount += 1
            directBootstrapCalls.append((baseURL, bearerToken))
            return bootstrapResult
        }
        return try result.get()
    }

    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        let custom = lock.withLock { resolvedEndpointResult }
        if let custom {
            lock.withLock { bootstrapCallCount += 1 }
            return try custom.get()
        }
        let snapshot = try await fetchBootstrap()
        return (profile.baseURL, snapshot)
    }

    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: "Task \(taskId)", status: "running")
    }

    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        lock.withLock {
            chatHistoryCallCount += 1
            return chatHistoryResponse
        }
    }

    func fetchHealth() async throws -> ServerHealthSummary {
        lock.withLock {
            healthCallCount += 1
            return healthResponse
        }
    }

    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse {
        ChatSendResponse(correlationId: "corr-stub-1")
    }

    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        let events = lock.withLock { streamedReplyEvents }
        return AsyncThrowingStream { continuation in
            for event in events {
                continuation.yield(event)
            }
            continuation.finish()
        }
    }

    func stopManagerTurn(messageId: String) async throws {}

    func replyGate(
        taskId: String,
        gate: String,
        text: String,
        agendaItem: String?,
        option: String?
    ) async throws -> GateReplyResponse {
        let delay = lock.withLock { replyGateDelayNanoseconds }
        if delay > 0 {
            try await Task.sleep(nanoseconds: delay)
        }
        if let error = lock.withLock({ replyGateError }) {
            throw error
        }
        lock.withLock {
            replyGateCalls.append((taskId, gate, text))
        }
        return GateReplyResponse(taskId: taskId, delivered: "woke_planner")
    }

    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse {
        GateReplyResponse(taskId: taskId, delivered: "ended")
    }

    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        if let error = lock.withLock({ confirmRequestError }) {
            throw error
        }
        lock.withLock {
            confirmedRequestIds.append(requestId)
        }
        return ClientRequestDecisionResponse(requestId: requestId, state: "applied")
    }

    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse {
        ClientRequestDecisionResponse(requestId: requestId, state: "declined")
    }

    func registerPushToken(_ registration: PushTokenRegistration) async throws {
        lock.withLock {
            registeredPushTokens.append(registration)
        }
    }

    func disconnect() async throws {
        lock.withLock {
            disconnected = true
        }
    }

    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        let outputs: [SSEStreamOutput] = lock.withLock {
            streamStartCursors.append(lastEventId)
            if var queue = scriptedServerStreams, !queue.isEmpty {
                let next = queue.removeFirst()
                scriptedServerStreams = queue
                return next
            }
            return serverStreamOutputs
        }
        return AsyncThrowingStream { continuation in
            for output in outputs {
                continuation.yield(output)
            }
            continuation.finish()
        }
    }
}

@Suite("LooperStore State Transitions")
@MainActor
struct LooperStoreTests {
    @Test("Streams Manager chat deltas into assistant turn and finalizes cleanly")
    func streamingManagerChat() async throws {
        let server = try ServerProfile(
            name: "Home Mac",
            baseURL: URL(string: "https://home.example.com")!,
            deviceId: "dev-home"
        )
        let tokenStore = InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_home"])
        let profileStore = InMemoryServerProfileStore(profiles: [server], activeId: server.id)

        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "0.18.0", eventSeq: "e1:1"),
            streamedReplyEvents: [
                .turnStarted(canStop: true, canSteer: true),
                .phase(label: "Checking repository", activity: "grep", tool: "grep"),
                .delta("Hello "),
                .delta("from Looper!"),
                .final(text: "Hello from Looper!", outcome: "ok"),
            ]
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { _, _ in stub }
        )

        await store.sendMessage(text: "What's the status?")

        #expect(store.messages.count == 2)
        #expect(store.messages[0].role == .user)
        #expect(store.messages[0].content == "What's the status?")
        #expect(store.messages[1].role == .assistant)
        #expect(store.messages[1].content == "Hello from Looper!")
        #expect(store.messages[1].isStreaming == false)
        #expect(store.isSendingMessage == false)
    }

    @Test("Approving a Gate removes it optimistically and rolls back on failure")
    func gateApprovalOptimisticAndRollback() async throws {
        let server = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-work"
        )
        let gate = GateItem(
            taskId: "t-50",
            taskName: "Ship iOS App",
            step: "testflight-gate",
            topic: "Upload build to TestFlight?"
        )
        let snapshot = BootstrapSnapshot(
            serverVersion: "0.18.0",
            eventSeq: "e1:10",
            pendingGates: [gate]
        )
        let stub = StubLooperClient(deviceId: server.deviceId, bootstrapSnapshot: snapshot)

        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_work"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )
        await store.refreshBootstrap()
        #expect(store.snapshot?.pendingGates.count == 1)

        // First test failure -> rollback restores pending gate.
        stub.replyGateError = LooperAPIError.deviceReadOnly("read only")
        await store.replyToGate(gate, text: "Approve")
        #expect(store.snapshot?.pendingGates.count == 1)
        #expect(store.lastErrorMessage?.contains("read only") == true)

        // Now succeed -> pending gate is removed.
        stub.replyGateError = nil
        await store.replyToGate(gate, text: "Approve")
        #expect(store.snapshot?.pendingGates.isEmpty == true)
        #expect(stub.replyGateCalls.count == 1)
    }

    @Test("Foreground resume refreshes bootstrap and updates lastEventId")
    func foregroundResumeResync() async throws {
        let server = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-work"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "0.18.0", eventSeq: "e2:99")
        )
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_work"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        await store.handleForegroundResume()
        #expect(stub.bootstrapCallCount == 1)
        #expect(store.lastEventId == "e2:99")
        #expect(store.connectionState == .connected)
    }

    @Test("SSE resync_required triggers automatic bootstrap refresh")
    func sseResyncTriggersBootstrap() async throws {
        let server = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-work"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "0.18.0", eventSeq: "e3:500"),
            serverStreamOutputs: [.resyncRequired(reason: "server_restarted")]
        )
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_work"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        store.startEventStream()
        // Allow the background task to consume the scripted resync_required event.
        try await waitUntil {
            stub.bootstrapCallCount >= 1 && store.lastEventId == "e3:500"
        }

        #expect(stub.bootstrapCallCount >= 1)
        #expect(store.lastEventId == "e3:500")
        store.stopEventStream()
    }

    @Test("Cross-instance APNs push routing switches activeServerId before navigating to target Gate")
    func crossInstancePushNotificationRouting() async throws {
        let workServer = try ServerProfile(
            name: "Work Devbox",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-work-001"
        )
        let homeServer = try ServerProfile(
            name: "Home Mac",
            baseURL: URL(string: "https://home.example.com")!,
            deviceId: "dev-home-002"
        )

        let workStub = StubLooperClient(
            deviceId: workServer.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(
                serverVersion: "0.18.0",
                serverName: "Work Devbox",
                eventSeq: "work:1"
            )
        )
        let homeGate = GateItem(
            taskId: "t-home-7",
            taskName: "Nightly Backup",
            step: "confirm-prune",
            topic: "Prune old snapshots?"
        )
        let homeStub = StubLooperClient(
            deviceId: homeServer.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(
                serverVersion: "0.18.0",
                serverName: "Home Mac",
                eventSeq: "home:7",
                pendingGates: [homeGate]
            )
        )

        let tokenStore = InMemoryTokenStore(initial: [
            workServer.tokenKey: "looper_dev_work",
            homeServer.tokenKey: "looper_dev_home",
        ])
        let profileStore = InMemoryServerProfileStore(
            profiles: [workServer, homeServer],
            activeId: workServer.id
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { profile, _ in
                if profile?.deviceId == homeServer.deviceId {
                    return homeStub
                }
                return workStub
            }
        )

        #expect(store.activeServerId == workServer.id)
        #expect(store.selectedTab == .managerChat)

        let pushUserInfo: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-home-002",
                "event_kind": "gate_opened",
                "entity_id": "t-home-7:confirm-prune",
            ],
        ]
        let route = try #require(PushNotificationRoute.parse(userInfo: pushUserInfo))

        await store.handlePushNotification(route)

        #expect(store.activeServerId == homeServer.id)
        #expect(store.activeServer?.name == "Home Mac")
        #expect(store.selectedTab == .inbox)
        #expect(store.highlightedGateId == "t-home-7:confirm-prune")
        #expect(store.snapshot?.pendingGates.count == 1)
        #expect(homeStub.bootstrapCallCount == 1)
    }

    @Test("Direct token connection verifies bootstrap, persists credentials, and rejects invalid token or HTTP")
    func directTokenConnectionFlow() async throws {
        let tokenStore = InMemoryTokenStore()
        let profileStore = InMemoryServerProfileStore()
        let stub = StubLooperClient(
            deviceId: "dev-direct-01",
            bootstrapSnapshot: BootstrapSnapshot(
                serverVersion: "0.18.0",
                serverName: "Direct Mac",
                deviceId: "dev-direct-01",
                eventSeq: "d:1",
                deviceScope: .full
            )
        )
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { _, _ in stub }
        )

        // Rejects non-HTTPS remote URL.
        await #expect(throws: ServerURLValidationError.insecureScheme("remote.example.com")) {
            _ = try await store.connectWithDirectToken(
                serverURL: URL(string: "http://remote.example.com")!,
                deviceToken: "looper_dev_validtoken123"
            )
        }
        #expect(store.servers.isEmpty)

        // Rejects invalid token prefix.
        await #expect(throws: DirectTokenError.invalidPrefix) {
            _ = try await store.connectWithDirectToken(
                serverURL: URL(string: "https://remote.example.com")!,
                deviceToken: "not_a_device_token"
            )
        }

        // Rejects 401 unauthorized token without persisting credentials.
        stub.bootstrapResult = .failure(LooperAPIError.unauthorized)
        await #expect(throws: LooperAPIError.unauthorized) {
            _ = try await store.connectWithDirectToken(
                serverURL: URL(string: "https://remote.example.com")!,
                deviceToken: "looper_dev_revokedtoken"
            )
        }
        #expect(store.servers.isEmpty)
        #expect(tokenStore.count == 0)

        // Succeeds on valid bootstrap response and activates server immediately.
        stub.bootstrapResult = .success(BootstrapSnapshot(
            serverVersion: "0.18.0",
            serverName: "Direct Mac",
            deviceId: "dev-direct-01",
            eventSeq: "d:1",
            deviceScope: .full
        ))
        let profile = try await store.connectWithDirectToken(
            serverURL: URL(string: "https://remote.example.com/")!,
            deviceToken: "looper_dev_validtoken123"
        )
        #expect(profile.name == "Direct Mac")
        #expect(profile.deviceId == "dev-direct-01")
        #expect(store.activeServerId == profile.id)
        #expect(store.connectionState == .connected)
        #expect(try tokenStore.load(forKey: profile.tokenKey) == "looper_dev_validtoken123")
    }

    @Test("Multi-endpoint failover in store records active fallback URL and supports editing alternates")
    func storeMultiEndpointFailoverAndEditing() async throws {
        let primaryURL = URL(string: "https://tunnel.example.com")!
        let fallbackURL = URL(string: "https://mac.tailnet.ts.net")!
        let server = try ServerProfile(
            name: "Studio Mac",
            baseURL: primaryURL,
            alternateURLs: [fallbackURL],
            deviceId: "dev-studio"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "0.18.0", eventSeq: "fb:9")
        )
        stub.resolvedEndpointResult = .success((
            url: fallbackURL,
            snapshot: BootstrapSnapshot(serverVersion: "0.18.0", eventSeq: "fb:9")
        ))

        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_studio"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        await store.refreshBootstrap()
        #expect(store.connectionState == .connected)
        #expect(store.activeEndpointURL == fallbackURL)
        #expect(store.isUsingFallbackEndpoint == true)

        let extraURL = URL(string: "https://studio-lan.example.com")!
        try store.addAlternateURL(extraURL, to: server.id)
        #expect(store.activeServer?.alternateURLs.contains(extraURL) == true)

        store.removeAlternateURL(fallbackURL, from: server.id)
        #expect(store.activeServer?.alternateURLs.contains(fallbackURL) == false)
        #expect(store.activeEndpointURL == primaryURL)
    }

    @Test("Incoming looper://pair deep link stages pendingIncomingPairingURI for confirmation")
    func incomingDeepLinkStaging() throws {
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(),
            profileStore: InMemoryServerProfileStore()
        )
        let url = URL(string: "looper://pair?url=https%3A%2F%2Flooper.example.com&code=LINK-7777&name=Office")!
        let parsed = try store.handleIncomingURL(url)
        #expect(parsed.code == "LINK-7777")
        #expect(store.pendingIncomingPairingURI == parsed)
    }

    @Test("SSE activity events debounce into one bootstrap refresh and resync_required restarts SSE with updated lastEventId")
    func sseActivityDebounceAndResyncRestart() async throws {
        let server = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-sse"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "0.18.0", deviceId: "dev-sse", eventSeq: "e4:200")
        )
        stub.scriptedBootstrapResults = [
            .success(BootstrapSnapshot(serverVersion: "0.18.0", deviceId: "dev-sse", eventSeq: "e4:200")),
            .success(BootstrapSnapshot(serverVersion: "0.18.0", deviceId: "dev-sse", eventSeq: "e4:203")),
        ]
        stub.scriptedServerStreams = [
            // Stream 1: resync_required -> refreshes bootstrap (lastEventId becomes "e4:200") and restarts stream.
            [.resyncRequired(reason: "ring_buffer_overflow")],
            // Stream 2: receives burst of 3 activity events -> debounced into a single bootstrap refresh.
            [
                .event(SSEEvent(id: "e4:201", event: "activity", data: #"{"task_id":"t-1"}"#)),
                .event(SSEEvent(id: "e4:202", event: "activity", data: #"{"task_id":"t-1"}"#)),
                .event(SSEEvent(id: "e4:203", event: "activity", data: #"{"task_id":"t-1"}"#)),
            ],
        ]

        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_sse"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            activityDebounceNanoseconds: 40_000_000,
            clientFactory: { _, _ in stub }
        )

        store.startEventStream()
        try await waitUntil {
            stub.streamStartCursors.count >= 2
                && store.lastEventId == "e4:203"
                && stub.bootstrapCallCount >= 2
        }
        store.stopEventStream()

        #expect(stub.streamStartCursors.count >= 2)
        #expect(stub.streamStartCursors[0] == nil)
        #expect(stub.streamStartCursors[1] == "e4:200")
        #expect(store.lastEventId == "e4:203")
        // 1 refresh from resync_required + 1 coalesced debounced refresh from the 3 activity events.
        #expect(stub.bootstrapCallCount == 2)
    }

    @Test("Re-pairing same deviceId cleans old Keychain token and resolved endpoint, and copySnapshot preserves deviceId")
    func repairCleanupAndCopySnapshotDeviceId() async throws {
        let oldProfile = try ServerProfile(
            name: "Old Name",
            baseURL: URL(string: "https://old.example.com")!,
            deviceId: "dev-same"
        )
        let tokenStore = InMemoryTokenStore(initial: [oldProfile.tokenKey: "looper_dev_old"])
        let profileStore = InMemoryServerProfileStore(profiles: [oldProfile], activeId: oldProfile.id)
        let gate = GateItem(taskId: "t-1", taskName: "Deploy", step: "approve", topic: "Ship?")
        let stub = StubLooperClient(
            deviceId: "dev-same",
            bootstrapSnapshot: BootstrapSnapshot(
                serverVersion: "0.18.0",
                deviceId: "dev-same",
                eventSeq: "e1:1",
                pendingGates: [gate]
            )
        )
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { _, _ in stub }
        )
        await store.refreshBootstrap()
        #expect(store.resolvedEndpointByServerId[oldProfile.id] == oldProfile.baseURL)

        let newProfile = try await store.connectWithDirectToken(
            serverURL: URL(string: "https://new.example.com")!,
            deviceToken: "looper_dev_fresh"
        )
        try await Task.sleep(nanoseconds: 20_000_000)
        #expect(newProfile.id != oldProfile.id)
        #expect(try tokenStore.load(forKey: oldProfile.tokenKey) == nil)
        #expect(try tokenStore.load(forKey: newProfile.tokenKey) == "looper_dev_fresh")
        #expect(store.resolvedEndpointByServerId[oldProfile.id] == nil)
        #expect(store.resolvedEndpointByServerId[newProfile.id] == newProfile.baseURL)
        // Initial refreshBootstrap auto-started SSE on oldProfile, and connectWithDirectToken started SSE on newProfile.
        #expect(stub.streamStartCursors.count == 2)

        // Optimistic gate reply via copySnapshot must preserve deviceId.
        await store.replyToGate(gate, text: "Approved")
        #expect(store.snapshot?.deviceId == "dev-same")
        #expect(store.snapshot?.pendingGates.isEmpty == true)
        store.stopEventStream()
    }

    @Test("Concurrent refreshBootstrap calls deduplicate and server switch prevents stale rollback cross-talk")
    func refreshDeduplicationAndCrossServerIsolation() async throws {
        let serverA = try ServerProfile(
            name: "Server A",
            baseURL: URL(string: "https://a.example.com")!,
            deviceId: "dev-a"
        )
        let serverB = try ServerProfile(
            name: "Server B",
            baseURL: URL(string: "https://b.example.com")!,
            deviceId: "dev-b"
        )
        let gateA = GateItem(taskId: "t-a", taskName: "Task A", step: "s-a", topic: "Approve A")
        let stubA = StubLooperClient(
            deviceId: serverA.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "1.0", deviceId: "dev-a", eventSeq: "a:1", pendingGates: [gateA])
        )
        stubA.bootstrapDelayNanoseconds = 60_000_000
        stubA.replyGateDelayNanoseconds = 80_000_000
        stubA.replyGateError = LooperAPIError.networkError("timeout")

        let stubB = StubLooperClient(
            deviceId: serverB.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "1.0", deviceId: "dev-b", eventSeq: "b:1")
        )
        stubB.chatHistoryResponse = ChatHistoryResponse(
            messages: [
                ChatHistoryMessage(messageId: "m-1", role: "user", content: "Hi B", createdAt: "2026-12-14T08:00:00Z"),
                ChatHistoryMessage(messageId: "m-2", role: "assistant", content: "Hello from B", createdAt: "2026-12-14T08:00:01Z"),
            ],
            hasMore: false,
            nextBefore: nil
        )
        stubB.healthResponse = ServerHealthSummary(status: "ok", version: "2.15.80", schedulerRunning: true)

        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [
                serverA.tokenKey: "looper_dev_a",
                serverB.tokenKey: "looper_dev_b",
            ]),
            profileStore: InMemoryServerProfileStore(profiles: [serverA, serverB], activeId: serverA.id),
            clientFactory: { profile, _ in
                profile?.deviceId == serverB.deviceId ? stubB : stubA
            }
        )

        // Two overlapping refreshBootstrap() calls for serverA coalesce into 1 network request.
        async let r1: Void = store.refreshBootstrap()
        async let r2: Void = store.refreshBootstrap()
        _ = await (r1, r2)
        #expect(stubA.bootstrapCallCount == 1)

        // Start a failing gate reply on Server A, immediately switch to Server B:
        // Server A's failure must NOT roll back Server B's snapshot or set Server B's error.
        let replyTask = Task { await store.replyToGate(gateA, text: "Approve") }
        try await Task.sleep(nanoseconds: 15_000_000)
        await store.selectServer(serverB.id)
        await replyTask.value

        #expect(store.activeServerId == serverB.id)
        #expect(store.snapshot?.deviceId == "dev-b")
        #expect(store.lastErrorMessage == nil)

        // Chat history & health load cleanly on Server B.
        await store.loadChatHistoryIfNeeded()
        #expect(store.messages.count == 2)
        #expect(stubB.chatHistoryCallCount == 1)
        await store.loadChatHistoryIfNeeded()
        #expect(stubB.chatHistoryCallCount == 1)

        await store.refreshHealth()
        #expect(store.serverHealth?.schedulerRunning == true)
        #expect(stubB.healthCallCount == 1)
        store.stopEventStream()
    }

    @Test("SSE stream clears isEventStreamActive on exit and refreshBootstrap auto-restarts inactive SSE")
    func eventStreamZombieCleanupAndAutoRestartOnRefresh() async throws {
        let server = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://studio.example.com")!,
            deviceId: "dev-zombie"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.17.0", eventSeq: "z:1"),
            serverStreamOutputs: [] // Immediately completes (EOF)
        )
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_zombie"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        #expect(store.isEventStreamActive == false)
        await store.refreshBootstrap()
        #expect(store.connectionState == .connected)
        // Allow the short-lived stub stream to exit and trigger its generation-guarded defer cleanup.
        try await Task.sleep(nanoseconds: 30_000_000)
        #expect(store.isEventStreamActive == false)
        #expect(stub.streamStartCursors.count == 1)

        // Subsequent refreshBootstrap sees !isEventStreamActive and auto-starts SSE again.
        await store.refreshBootstrap()
        try await Task.sleep(nanoseconds: 30_000_000)
        #expect(stub.streamStartCursors.count == 2)
        store.stopEventStream()
    }

    @Test("Endpoint mutations on active server trigger reconnect/refresh automatically")
    func endpointMutationsTriggerReconnect() async throws {
        let ep1 = try ServerEndpoint(url: URL(string: "https://192.168.1.50:8767")!, kind: .directLAN)
        let ep2 = try ServerEndpoint(url: URL(string: "https://studio.relay.example.com")!, kind: .relay)
        let server = try ServerProfile(name: "Studio Mac", endpoints: [ep1, ep2], deviceId: "dev-ep-mut")
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.17.0", eventSeq: "ep:1")
        )
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_epmut"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        let ep3 = try ServerEndpoint(url: URL(string: "https://100.64.1.2:8767")!, kind: .directLAN)
        try store.addEndpoint(ep3, to: server.id)
        try await waitUntil { stub.bootstrapCallCount >= 1 && !store.isRefreshing }
        let countAfterAdd = stub.bootstrapCallCount
        #expect(countAfterAdd >= 1)

        let updatedEP3 = try ServerEndpoint(
            url: URL(string: "https://100.64.1.2:8767")!,
            kind: .directLAN,
            pinnedCertSHA256: String(repeating: "a", count: 64)
        )
        try store.updateEndpoint(updatedEP3, in: server.id)
        try await waitUntil { stub.bootstrapCallCount > countAfterAdd && !store.isRefreshing }
        let countAfterUpdate = stub.bootstrapCallCount
        #expect(countAfterUpdate > countAfterAdd)

        store.moveEndpoints(fromOffsets: IndexSet(integer: 2), toOffset: 0, in: server.id)
        try await waitUntil { stub.bootstrapCallCount > countAfterUpdate && !store.isRefreshing }
        let countAfterMove = stub.bootstrapCallCount
        #expect(countAfterMove > countAfterUpdate)

        store.removeEndpoint(url: ep3.url, from: server.id)
        try await waitUntil { stub.bootstrapCallCount > countAfterMove && !store.isRefreshing }
        #expect(stub.bootstrapCallCount > countAfterMove)
        store.stopEventStream()
    }

    @Test("handleDeepLinkURL routes looper://task/<taskId> and looper://gates without invoking pairing")
    func deepLinkNavigationRouting() throws {
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(),
            profileStore: InMemoryServerProfileStore()
        )
        store.selectedTab = .managerChat

        let taskURL = URL(string: "looper://task/task-live-42")!
        #expect(store.handleDeepLinkURL(taskURL) == true)
        #expect(store.selectedTab == .workbench)
        #expect(store.highlightedTaskId == "task-live-42")
        #expect(store.pendingIncomingPairingURI == nil)

        let gatesURL = URL(string: "looper://gates")!
        #expect(store.handleDeepLinkURL(gatesURL) == true)
        #expect(store.selectedTab == .inbox)
        #expect(store.highlightedTaskId == nil)

        // Pairing URLs are NOT consumed by handleDeepLinkURL.
        let pairURL = URL(string: "looper://pair?url=https%3A%2F%2Flooper.example.com&code=PAIR1234")!
        #expect(store.handleDeepLinkURL(pairURL) == false)
    }

    @Test("loadChatHistoryIfNeeded(force: true) and foreground resume update non-empty messages, and session filter blocks ghost threads")
    func chatHistoryForceRefreshAndSessionFilter() async throws {
        let server = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://work.example.com")!,
            deviceId: "dev-chat-sync"
        )
        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.17.0", eventSeq: "c:1")
        )
        stub.chatHistoryResponse = ChatHistoryResponse(
            messages: [
                ChatHistoryMessage(messageId: "m-1", role: "user", content: "Hello", createdAt: "2026-12-15T08:00:00Z"),
                ChatHistoryMessage(messageId: "m-2", role: "assistant", content: "Hi there", createdAt: "2026-12-15T08:00:01Z"),
            ],
            hasMore: false,
            nextBefore: nil
        )
        let store = LooperStore(
            tokenStore: InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_chatsync"]),
            profileStore: InMemoryServerProfileStore(profiles: [server], activeId: server.id),
            clientFactory: { _, _ in stub }
        )

        await store.loadChatHistoryIfNeeded()
        #expect(store.messages.count == 2)

        // Server receives a new reply from desktop/other device.
        stub.chatHistoryResponse = ChatHistoryResponse(
            messages: [
                ChatHistoryMessage(messageId: "m-1", role: "user", content: "Hello", createdAt: "2026-12-15T08:00:00Z"),
                ChatHistoryMessage(messageId: "m-2", role: "assistant", content: "Hi there", createdAt: "2026-12-15T08:00:01Z"),
                ChatHistoryMessage(messageId: "m-3", role: "user", content: "From desktop", createdAt: "2026-12-15T08:05:00Z"),
                ChatHistoryMessage(messageId: "m-4", role: "assistant", content: "Desktop reply", createdAt: "2026-12-15T08:05:02Z"),
            ],
            hasMore: false,
            nextBefore: nil
        )

        // Pull-to-refresh (force: true) MUST replace/update non-empty messages.
        await store.loadChatHistoryIfNeeded(force: true)
        #expect(store.messages.count == 4)
        #expect(store.messages.last?.content == "Desktop reply")

        // Foreground resume also refreshes chat history with newer server messages.
        stub.chatHistoryResponse = ChatHistoryResponse(
            messages: stub.chatHistoryResponse.messages + [
                ChatHistoryMessage(messageId: "m-5", role: "assistant", content: "Resume reply", createdAt: "2026-12-15T08:06:00Z"),
            ],
            hasMore: false,
            nextBefore: nil
        )
        await store.handleForegroundResume()
        #expect(store.messages.count == 5)
        #expect(store.messages.last?.content == "Resume reply")

        // Session switcher filtering blocks non-web group/dm sessions without web sessionId.
        let sessions = [
            ManagerSessionInfo(key: "main", kind: "main", name: "Main", sessionId: nil),
            ManagerSessionInfo(key: "operator:web:op-1", kind: "operator", name: "Web Thread", sessionId: "op-1"),
            ManagerSessionInfo(key: "group:chat:g-123", kind: "group", name: "Group Chat", sessionId: nil),
            ManagerSessionInfo(key: "dm:chat:u-456", kind: "dm", name: "Direct Message", sessionId: nil),
        ]
        let selectable = sessions.filter(\.isSelectableOperatorSession)
        #expect(selectable.map(\.key) == ["main", "operator:web:op-1"])

        store.chatSessionId = "main"
        #expect(store.activeSessionTitle == "Desktop Main")
        store.stopEventStream()
    }

    @MainActor
    private func waitUntil(
        timeoutNanoseconds: UInt64 = 2_000_000_000,
        pollNanoseconds: UInt64 = 10_000_000,
        _ predicate: @MainActor () -> Bool
    ) async throws {
        let start = ContinuousClock.now
        let timeout = Duration.nanoseconds(Int64(timeoutNanoseconds))
        while !predicate() {
            if ContinuousClock.now - start >= timeout { break }
            try await Task.sleep(nanoseconds: pollNanoseconds)
        }
    }
}
