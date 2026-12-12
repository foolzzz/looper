import Foundation
import Testing
@testable import LooperKit

/// Deterministic stub client for testing `LooperStore` state transitions.
final class StubLooperClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()

    let deviceId: String
    var bootstrapResult: Result<BootstrapSnapshot, any Error>
    var replyGateError: (any Error)?
    var confirmRequestError: (any Error)?
    var streamedReplyEvents: [ManagerReplyEvent]
    var serverStreamOutputs: [SSEStreamOutput]

    private(set) var bootstrapCallCount = 0
    private(set) var replyGateCalls: [(taskId: String, gate: String, text: String)] = []
    private(set) var confirmedRequestIds: [String] = []
    private(set) var registeredPushTokens: [PushTokenRegistration] = []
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
        let result = lock.withLock {
            bootstrapCallCount += 1
            return bootstrapResult
        }
        return try result.get()
    }

    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: "Task \(taskId)", status: "running")
    }

    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [], hasMore: false, nextBefore: nil)
    }

    func fetchHealth() async throws -> ServerHealthSummary {
        ServerHealthSummary(status: "ok", version: "0.18.0")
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
        let outputs = lock.withLock { serverStreamOutputs }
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
        try await Task.sleep(nanoseconds: 50_000_000)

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
}
