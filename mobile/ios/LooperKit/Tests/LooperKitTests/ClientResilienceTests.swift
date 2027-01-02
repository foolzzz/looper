import Foundation
import Testing
@testable import LooperKit

@Suite("iOS Client SSE, Store Generation, Optimistic Rollback & Board Alignment")
struct ClientResilienceTests {
    // MARK: - 1. Direct Chat Incomplete EOF & Unsaved Final Reply Semantics

    @Test("streamManagerReply emits incompleteStream when EOF occurs before answer.final")
    func streamManagerReplyEmitsIncompleteStreamOnPrematureEOF() async throws {
        let transport = MockSSETransport(scriptedStreams: [
            [
                Data("event: answer.delta\ndata: {\"text\":\"Partial reply\"}\n\n".utf8),
            ],
        ])
        let tokenStore = InMemoryTokenStore()
        let profile = try ServerProfile(
            name: "Local",
            baseURL: URL(string: "http://127.0.0.1:8767")!,
            deviceId: "dev-chat-eof"
        )
        try tokenStore.save(token: "looper_dev_eof", forKey: profile.tokenKey)

        let sseClient = SSEStreamClient(transport: transport, sleep: { _ in })
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, sseClient: sseClient)

        var events: [ManagerReplyEvent] = []
        for try await event in client.streamManagerReply(correlationId: "corr-eof-1") {
            events.append(event)
        }

        #expect(events.count == 2)
        #expect(events[0] == .delta("Partial reply"))
        if case .incompleteStream(let reason) = events[1] {
            #expect(!reason.isEmpty)
        } else {
            Issue.record("Expected trailing .incompleteStream on EOF without answer.final")
        }
    }

    @Test("streamManagerReply does not emit incompleteStream after a normal answer.final frame")
    func streamManagerReplyCompletesCleanlyAfterFinal() async throws {
        let transport = MockSSETransport(scriptedStreams: [
            [
                Data("event: answer.delta\ndata: {\"text\":\"Hello\"}\n\n".utf8),
                Data("event: answer.final\ndata: {\"text\":\"Hello world\",\"outcome\":\"answered\"}\n\n".utf8),
            ],
        ])
        let tokenStore = InMemoryTokenStore()
        let profile = try ServerProfile(
            name: "Local",
            baseURL: URL(string: "http://127.0.0.1:8767")!,
            deviceId: "dev-chat-ok"
        )
        try tokenStore.save(token: "looper_dev_ok", forKey: profile.tokenKey)

        let sseClient = SSEStreamClient(transport: transport, sleep: { _ in })
        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, sseClient: sseClient)

        var events: [ManagerReplyEvent] = []
        for try await event in client.streamManagerReply(correlationId: "corr-ok-1") {
            events.append(event)
        }

        #expect(events == [
            .delta("Hello"),
            .final(text: "Hello world", outcome: "answered"),
        ])
    }

    @Test("mapManagerReplyEvent flags unsaved answer.final payloads when persisted or saved is false")
    func mapManagerReplyEventDetectsUnsavedFinal() {
        let unsavedFrame = SSEEvent(
            event: "answer.final",
            data: #"{"text":"Reply text","outcome":"answered","persisted":false,"save_error":"db_timeout"}"#
        )
        let mapped = LooperAPIClient.mapManagerReplyEvent(unsavedFrame)
        #expect(mapped == .final(text: "Reply text", outcome: "unsaved"))
        #expect(ManagerReplyEvent.isUnsavedOutcome("unsaved"))
        #expect(ManagerReplyEvent.isUnsavedOutcome("save_failed"))
        #expect(!ManagerReplyEvent.isUnsavedOutcome("answered"))
    }

    // MARK: - 2. Per-Card Optimistic Needs You Rollback

    @Test("Failing 1-tap Needs You approval rolls back only the failed card without clobbering concurrent successes")
    @MainActor
    func perCardOptimisticRollbackPreservesConcurrentBoardChanges() async throws {
        let server = try ServerProfile(
            name: "Primary",
            baseURL: URL(string: "http://127.0.0.1:8767")!,
            deviceId: "dev-rollback",
            scope: .full
        )
        let tokenStore = InMemoryTokenStore()
        try tokenStore.save(token: "tok", forKey: server.tokenKey)
        let profileStore = InMemoryServerProfileStore(profiles: [server], activeId: server.id)

        let cardA = TaskBoardItem(
            cardId: "task:t-a",
            taskId: "t-a",
            workItemId: "wi-a",
            title: "Task A",
            status: "waiting_user",
            column: .needsYou,
            needsYou: TaskBoardNeedsYouAction(
                itemId: "wi-a",
                askId: "ask-a",
                question: "Approve A?",
                options: [TaskBoardNeedsYouOption(key: "yes", label: "Approve", isRecommended: true)],
                expectedVersion: 1
            )
        )
        let cardB = TaskBoardItem(
            cardId: "task:t-b",
            taskId: "t-b",
            workItemId: "wi-b",
            title: "Task B",
            status: "waiting_user",
            column: .needsYou,
            needsYou: TaskBoardNeedsYouAction(
                itemId: "wi-b",
                askId: "ask-b",
                question: "Approve B?",
                options: [TaskBoardNeedsYouOption(key: "yes", label: "Approve", isRecommended: true)],
                expectedVersion: 1
            )
        )
        let cardBResolved = cardB.resolvingNeedsYou(nextColumn: .inProgress)
        let cardCNew = TaskBoardItem(
            cardId: "task:t-c",
            taskId: "t-c",
            title: "New Task C",
            status: "running",
            column: .inProgress
        )

        let gate = AsyncSignalGate()
        let stub = ResilienceStubClient(
            initialBoardItems: [cardA, cardB],
            onAnswerWorkItem: { req in
                if req.itemId == "wi-a" {
                    await gate.wait()
                    throw LooperAPIError.networkError("transient failure for A")
                }
                let updatedItem = WorkItem(
                    itemId: req.itemId,
                    title: "Task B",
                    summary: "",
                    status: "in_progress",
                    version: 2
                )
                return WorkItemAnswerResult(item: updatedItem)
            },
            boardItemsAfterB: [cardA, cardBResolved, cardCNew]
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { _, _ in stub }
        )

        await store.refreshTaskBoard()
        #expect(store.taskBoardItems.count == 2)

        // Start approving Card A (blocks inside answerWorkItem)
        let taskA = Task {
            await store.submitNeedsYouDecision(item: cardA, choiceId: "yes")
        }
        try await Task.sleep(nanoseconds: 30_000_000)

        // Card A should optimistically be in_progress
        #expect(store.taskBoardItems.first(where: { $0.id == cardA.id })?.column == TaskBoardColumn.inProgress)

        // While Card A is in flight, Card B succeeds and server board adds Card C
        stub.switchToPostBBoard()
        let resultB = await store.submitNeedsYouDecision(item: cardB, choiceId: "yes")
        if case .failure(let err) = resultB {
            Issue.record("Expected Card B approval to succeed, got \(err)")
        }

        // Release Card A so it fails and rolls back
        await gate.signal()
        let resultA = await taskA.value
        if case .success = resultA {
            Issue.record("Expected Card A approval to fail")
        }

        // Card A rolled back to needsYou, while Card B stays inProgress and Card C is preserved!
        #expect(store.taskBoardItems.first(where: { $0.id == cardA.id })?.column == TaskBoardColumn.needsYou)
        #expect(store.taskBoardItems.first(where: { $0.id == cardA.id })?.needsYou != nil)
        #expect(store.taskBoardItems.first(where: { $0.id == cardB.id })?.column == TaskBoardColumn.inProgress)
        #expect(store.taskBoardItems.contains(where: { $0.id == cardCNew.id }))
        #expect(store.taskBoardColumnCounts.needsYou == 1)
        #expect(store.taskBoardColumnCounts.inProgress == 2)
    }

    // MARK: - 3. Resync Restores Automations & Contract Gates

    @Test("SSE resync_required restores both Automations and Contract Gates refreshes")
    @MainActor
    func resyncRequiredRestoresAutomationsAndContractGates() async throws {
        let server = try ServerProfile(
            name: "Primary",
            baseURL: URL(string: "http://127.0.0.1:8767")!,
            deviceId: "dev-resync"
        )
        let tokenStore = InMemoryTokenStore()
        try tokenStore.save(token: "tok", forKey: server.tokenKey)
        let profileStore = InMemoryServerProfileStore(profiles: [server], activeId: server.id)

        let stub = ResilienceStubClient(
            scriptedServerStreams: [
                [.resyncRequired(reason: "ring_buffer_overflow")],
                [],
            ],
            automationsToReturn: [
                AutomationSummary(
                    automationId: "auto-1",
                    name: "Nightly Audit",
                    kind: "cron",
                    enabled: true
                ),
            ],
            contractGatesToReturn: [
                ContractGateSummary(
                    decisionId: "gate-1",
                    actionClass: "deploy",
                    basisKind: "missing_evidence"
                ),
            ]
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { _, _ in stub }
        )

        store.startEventStream()
        for _ in 0 ..< 40 {
            if stub.automationsFetchCount > 0 && stub.contractGatesFetchCount > 0 {
                break
            }
            try await Task.sleep(nanoseconds: 15_000_000)
        }
        store.stopEventStream()

        #expect(stub.automationsFetchCount >= 1)
        #expect(stub.contractGatesFetchCount >= 1)
        #expect(store.automations.map { $0.automationId } == ["auto-1"])
        #expect(store.contractGateDecisions.map { $0.decisionId } == ["gate-1"])
    }

    // MARK: - 4. Connection Generation Isolation on Disconnect & Server Switch

    @Test("Late disconnect completion for server A never overwrites newly selected server C")
    @MainActor
    func disconnectLateResponseDoesNotOverwriteSelectedServer() async throws {
        let serverA = try ServerProfile(name: "Server A", baseURL: URL(string: "http://127.0.0.1:8767")!, deviceId: "dev-a")
        let serverB = try ServerProfile(name: "Server B", baseURL: URL(string: "http://127.0.0.1:8768")!, deviceId: "dev-b")
        let serverC = try ServerProfile(name: "Server C", baseURL: URL(string: "http://127.0.0.1:8769")!, deviceId: "dev-c")

        let tokenStore = InMemoryTokenStore()
        try tokenStore.save(token: "tok-a", forKey: serverA.tokenKey)
        try tokenStore.save(token: "tok-b", forKey: serverB.tokenKey)
        try tokenStore.save(token: "tok-c", forKey: serverC.tokenKey)

        let profileStore = InMemoryServerProfileStore(
            profiles: [serverA, serverB, serverC],
            activeId: serverA.id
        )

        let disconnectGate = AsyncSignalGate()
        let stubA = ResilienceStubClient(
            serverName: "Server A",
            onDisconnect: { await disconnectGate.wait() }
        )
        let stubB = ResilienceStubClient(serverName: "Server B")
        let stubC = ResilienceStubClient(serverName: "Server C")

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { profile, _ in
                switch profile?.id {
                case serverA.id: return stubA
                case serverB.id: return stubB
                default: return stubC
                }
            }
        )

        let initialGen = store.connectionGeneration
        let disconnectTask = Task {
            await store.disconnectActiveServer()
        }
        try await Task.sleep(nanoseconds: 25_000_000)

        // While A's disconnect is in flight, user explicitly selects C.
        await store.selectServer(serverC.id, refresh: true)
        #expect(store.activeServerId == serverC.id)
        #expect(store.snapshot?.serverName == "Server C")
        #expect(store.connectionGeneration > initialGen)

        // Now A's disconnect completes late.
        await disconnectGate.signal()
        await disconnectTask.value

        // Server A is removed, but activeServerId MUST remain Server C (not overwritten to B!).
        #expect(store.servers.map { $0.id } == [serverB.id, serverC.id])
        #expect(store.activeServerId == serverC.id)
        #expect(store.snapshot?.serverName == "Server C")
        #expect(stubB.bootstrapFetchCount == 0)
        store.stopEventStream()
    }

    // MARK: - 5. Debounce Max-Wait Prevents Starvation Under Continuous Events

    @Test("Continuous SSE events still trigger refresh within activityDebounceMaxWaitNanoseconds")
    @MainActor
    func continuousEventsTriggerRefreshWithinMaxWait() async throws {
        let server = try ServerProfile(
            name: "Primary",
            baseURL: URL(string: "http://127.0.0.1:8767")!,
            deviceId: "dev-debounce"
        )
        let tokenStore = InMemoryTokenStore()
        try tokenStore.save(token: "tok", forKey: server.tokenKey)
        let profileStore = InMemoryServerProfileStore(profiles: [server], activeId: server.id)

        let stub = ResilienceStubClient(serverName: "Primary")
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 120_000_000,       // 120ms debounce
            activityDebounceMaxWaitNanoseconds: 200_000_000, // 200ms max-wait ceiling
            clientFactory: { _, _ in stub }
        )

        // Emit events every 40ms (faster than the 120ms debounce) for ~360ms.
        // Without max-wait, fetchBootstrap would never fire during this burst.
        let activityEvent = SSEEvent(event: "activity", data: #"{"kind":"tick"}"#)
        for _ in 0 ..< 9 {
            store.handleRealtimeServerEvent(activityEvent, for: server.id)
            try await Task.sleep(nanoseconds: 40_000_000)
        }

        // At least one refresh must have fired BEFORE the burst even ended!
        #expect(stub.bootstrapFetchCount >= 1)

        // After events stop, trailing refresh settles cleanly.
        try await Task.sleep(nanoseconds: 180_000_000)
        #expect(stub.bootstrapFetchCount >= 1)
        store.stopEventStream()
    }

    // MARK: - 6. Task Board Display Alignment (Seat Name, Diff vs Comment Files, Steer Receipt)

    @Test("TaskBoardActiveWorker decodes server role_kind, role_key, and title into real seat name")
    func activeWorkerDecodesServerSeatFields() throws {
        let json = #"""
        {
          "dispatch_id": "disp-42",
          "role_kind": "review",
          "role_key": "security-reviewer",
          "title": "Security Auditor",
          "state": "working",
          "tool_name": "rg_search"
        }
        """#
        let worker = try JSONDecoder().decode(TaskBoardActiveWorker.self, from: Data(json.utf8))
        #expect(worker.dispatchId == "disp-42")
        #expect(worker.role == "security-reviewer")
        #expect(worker.label == "Security Auditor")
        #expect(worker.displayName == "Security Auditor")

        // Fallback when title is absent: uses role_key instead of hardcoded "worker"
        let noTitleJSON = #"""
        {
          "dispatch_id": "disp-43",
          "role_kind": "work",
          "role_key": "ios-engineer",
          "state": "working"
        }
        """#
        let workerNoTitle = try JSONDecoder().decode(TaskBoardActiveWorker.self, from: Data(noTitleJSON.utf8))
        #expect(workerNoTitle.role == "ios-engineer")
        #expect(workerNoTitle.displayName == "ios-engineer")
    }

    @Test("TaskBoardItem decodes diff_changed_files separately from open_comment_files and open_comment_count")
    func taskBoardItemSeparatesChangedFilesAndCommentFiles() throws {
        let json = #"""
        {
          "card_id": "task:t-diff",
          "task_id": "t-diff",
          "title": "Refactor SSE",
          "board_column": "in_progress",
          "diff_changed_files": null,
          "open_comment_files": 2,
          "open_comment_count": 5
        }
        """#
        let item = try JSONDecoder().decode(TaskBoardItem.self, from: Data(json.utf8))
        #expect(item.diffChangedFiles == 0)
        #expect(item.openCommentFiles == 2)
        #expect(item.openCommentCount == 5)

        let optimistic = item.resolvingNeedsYou(nextColumn: .inProgress)
        #expect(optimistic.openCommentFiles == 2)
        #expect(optimistic.openCommentCount == 5)
    }

    @Test("MidTurnSteerReceipt preserves raw wire delivery_mode and fallback_reason")
    func midTurnSteerReceiptDistinguishesDeliveryOutcomes() throws {
        let steeredJSON = #"""
        {
          "task_id": "t-1",
          "to": "disp-1",
          "matched_dispatches": ["disp-1"],
          "delivery_mode": "steered",
          "fallback_reason": null,
          "interrupt_status": "none",
          "message_id": 11
        }
        """#
        let steeredResp = try JSONDecoder().decode(LiveWorkerSendResponse.self, from: Data(steeredJSON.utf8))
        let steeredReceipt = MidTurnSteerReceipt(
            taskId: steeredResp.taskId,
            dispatchId: "disp-1",
            deliveryMode: MidTurnSteerDeliveryMode(fromWire: steeredResp.deliveryMode),
            rawDeliveryMode: steeredResp.deliveryMode,
            fallbackReason: steeredResp.fallbackReason
        )
        #expect(steeredReceipt.deliveryMode == .steer)
        #expect(steeredReceipt.wasSteered)
        #expect(!steeredReceipt.wasWokenOrResumed)
        #expect(steeredReceipt.fallbackReason == nil)

        let queuedJSON = #"""
        {
          "task_id": "t-1",
          "to": "disp-1",
          "matched_dispatches": ["disp-1"],
          "delivery_mode": "queued_after_turn",
          "fallback_reason": "runtime_no_mid_turn_input",
          "interrupt_status": "none",
          "message_id": 12
        }
        """#
        let queuedResp = try JSONDecoder().decode(LiveWorkerSendResponse.self, from: Data(queuedJSON.utf8))
        let queuedReceipt = MidTurnSteerReceipt(
            taskId: queuedResp.taskId,
            dispatchId: "disp-1",
            deliveryMode: MidTurnSteerDeliveryMode(fromWire: queuedResp.deliveryMode),
            rawDeliveryMode: queuedResp.deliveryMode,
            fallbackReason: queuedResp.fallbackReason
        )
        #expect(queuedReceipt.deliveryMode == .queued)
        #expect(!queuedReceipt.wasSteered)
        #expect(queuedReceipt.fallbackReason == "runtime_no_mid_turn_input")

        #expect(MidTurnSteerDeliveryMode(fromWire: "woken") == .steer)
        let wokenReceipt = MidTurnSteerReceipt(
            taskId: "t-1",
            dispatchId: "disp-1",
            deliveryMode: MidTurnSteerDeliveryMode(fromWire: "woken"),
            rawDeliveryMode: "woken"
        )
        #expect(wokenReceipt.wasWokenOrResumed)
    }
}

// MARK: - Test Helpers

private actor AsyncSignalGate {
    private var isSignaled = false
    private var continuations: [CheckedContinuation<Void, Never>] = []

    func wait() async {
        if isSignaled { return }
        await withCheckedContinuation { cont in
            continuations.append(cont)
        }
    }

    func signal() {
        isSignaled = true
        let pending = continuations
        continuations.removeAll()
        for cont in pending {
            cont.resume()
        }
    }
}

private final class ResilienceStubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    private let serverName: String
    private var boardItems: [TaskBoardItem]
    private let boardItemsAfterB: [TaskBoardItem]?
    private let onAnswerWorkItem: (@Sendable (WorkItemAnswerRequest) async throws -> WorkItemAnswerResult)?
    private let onDisconnect: (@Sendable () async -> Void)?
    private var scriptedServerStreams: [[SSEStreamOutput]]
    private let automationsToReturn: [AutomationSummary]
    private let contractGatesToReturn: [ContractGateSummary]

    private var _bootstrapFetchCount = 0
    private var _automationsFetchCount = 0
    private var _contractGatesFetchCount = 0

    var bootstrapFetchCount: Int { lock.withLock { _bootstrapFetchCount } }
    var automationsFetchCount: Int { lock.withLock { _automationsFetchCount } }
    var contractGatesFetchCount: Int { lock.withLock { _contractGatesFetchCount } }

    init(
        serverName: String = "Test Server",
        initialBoardItems: [TaskBoardItem] = [],
        onAnswerWorkItem: (@Sendable (WorkItemAnswerRequest) async throws -> WorkItemAnswerResult)? = nil,
        boardItemsAfterB: [TaskBoardItem]? = nil,
        onDisconnect: (@Sendable () async -> Void)? = nil,
        scriptedServerStreams: [[SSEStreamOutput]] = [],
        automationsToReturn: [AutomationSummary] = [],
        contractGatesToReturn: [ContractGateSummary] = []
    ) {
        self.serverName = serverName
        self.boardItems = initialBoardItems
        self.onAnswerWorkItem = onAnswerWorkItem
        self.boardItemsAfterB = boardItemsAfterB
        self.onDisconnect = onDisconnect
        self.scriptedServerStreams = scriptedServerStreams
        self.automationsToReturn = automationsToReturn
        self.contractGatesToReturn = contractGatesToReturn
    }

    func switchToPostBBoard() {
        lock.withLock {
            if let next = boardItemsAfterB {
                boardItems = next
            }
        }
    }

    private func makeSnapshot() -> BootstrapSnapshot {
        BootstrapSnapshot(
            serverVersion: "2.20.1",
            serverName: serverName,
            deviceId: "dev-resilience",
            eventSeq: "10",
            activeTasks: [],
            pendingGates: [],
            pendingClientRequests: []
        )
    }

    func fetchBootstrap() async throws -> BootstrapSnapshot {
        lock.withLock { _bootstrapFetchCount += 1 }
        return makeSnapshot()
    }

    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        lock.withLock { _bootstrapFetchCount += 1 }
        return makeSnapshot()
    }

    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        lock.withLock { _bootstrapFetchCount += 1 }
        return (profile.baseURL, makeSnapshot())
    }

    func fetchTaskBoard(
        projectId: String?,
        botId: String?,
        needsYouOnly: Bool?,
        includeDone: Bool?,
        search: String?,
        limit: Int?
    ) async throws -> TaskBoardResponse {
        let items = lock.withLock { boardItems }
        return TaskBoardResponse(items: items, supported: true)
    }

    func answerWorkItem(_ request: WorkItemAnswerRequest) async throws -> WorkItemAnswerResult {
        if let onAnswerWorkItem {
            return try await onAnswerWorkItem(request)
        }
        return WorkItemAnswerResult(
            item: WorkItem(itemId: request.itemId, title: "", summary: "", status: "in_progress", version: 2)
        )
    }

    func listAutomations(
        kind: String?,
        enabled: Bool?,
        managerId: String?,
        projectId: String?,
        limit: Int?
    ) async throws -> AutomationsListResult {
        lock.withLock { _automationsFetchCount += 1 }
        return AutomationsListResult(automations: automationsToReturn, supported: true)
    }

    func listContractGateDecisions(
        managerId: String?,
        actionClass: String?,
        basisKind: String?,
        demotedOnly: Bool?,
        limit: Int?
    ) async throws -> ContractGateDecisionsListResult {
        lock.withLock { _contractGatesFetchCount += 1 }
        return ContractGateDecisionsListResult(decisions: contractGatesToReturn, supported: true)
    }

    func disconnect() async throws {
        if let onDisconnect {
            await onDisconnect()
        }
    }

    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        let outputs: [SSEStreamOutput] = lock.withLock {
            if scriptedServerStreams.isEmpty { return [] }
            return scriptedServerStreams.removeFirst()
        }
        return AsyncThrowingStream { continuation in
            for output in outputs {
                continuation.yield(output)
            }
            continuation.finish()
        }
    }

    // Minimal unrelated stubs
    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(deviceId: "dev", deviceToken: "tok", scope: .full)
    }
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: taskId, status: "running", group: "in_progress")
    }
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [])
    }
    func fetchHealth() async throws -> ServerHealthSummary {
        ServerHealthSummary(status: "ok", version: "2.20.1")
    }
    func sendManagerMessage(
        text: String,
        sessionId: String?,
        messageId: String?,
        attachments: [ChatAttachmentUpload],
        language: String,
        delivery: String?
    ) async throws -> ChatSendResponse {
        ChatSendResponse(correlationId: "c1")
    }
    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        AsyncThrowingStream { $0.finish() }
    }
    func stopManagerTurn(messageId: String) async throws {}
    func replyGate(taskId: String, gate: String, text: String, agendaItem: String?, option: String?) async throws -> GateReplyResponse {
        try JSONDecoder().decode(GateReplyResponse.self, from: Data(#"{"status":"ok"}"#.utf8))
    }
    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse {
        try JSONDecoder().decode(GateReplyResponse.self, from: Data(#"{"status":"ok"}"#.utf8))
    }
    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        try JSONDecoder().decode(ClientRequestDecisionResponse.self, from: Data(#"{"status":"ok"}"#.utf8))
    }
    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse {
        try JSONDecoder().decode(ClientRequestDecisionResponse.self, from: Data(#"{"status":"ok"}"#.utf8))
    }
    func registerPushToken(_ registration: PushTokenRegistration) async throws {}
}
