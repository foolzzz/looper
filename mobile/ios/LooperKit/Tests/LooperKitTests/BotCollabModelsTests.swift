import Foundation
import Testing
@testable import LooperKit

@Suite("v2.19 Async Bot Mail & Multi-Bot Group Rooms (`/api/v1/bot_mail/*`, `/api/v1/bot_rooms/*`)")
struct BotCollabModelsTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-v219-01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_v219botcollab"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: deviceId,
            scope: scope
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    // MARK: - 1. Model Decoding (Full & Minimal Backward-Compatible Payloads)

    @Test("BotMailThread, BotMailMessage, BotGroupRoom, BotGroupRoomMember, and BotGroupRoomMessage decode full payloads")
    func decodesFullPayloads() throws {
        let threadListJSON = #"""
        {
          "threads": [
            {
              "thread_id": "bmt_a1b2c3d4e5f6",
              "subject": "Verify API pagination edge case",
              "kind": "question",
              "status": "circuit_broken",
              "initiator_bot_id": "bot-architect",
              "current_owner_bot_id": "bot-reviewer",
              "work_item_id": "wi_112233445566",
              "target_host_id": "host-studio-01",
              "hop_count": 3,
              "max_hops": 3,
              "effective_capabilities_json": ["read_repo", "run_tests"],
              "circuit_break_reason": "hop_limit_reached",
              "created_at": "2026-12-29T12:00:00Z",
              "updated_at": "2026-12-29T12:05:00Z",
              "closed_at": null
            }
          ],
          "next_cursor": "cursor-2"
        }
        """#

        let list = try JSONDecoder().decode(BotMailThreadsListResult.self, from: Data(threadListJSON.utf8))
        #expect(list.supported == true)
        #expect(list.nextCursor == "cursor-2")
        #expect(list.threads.count == 1)
        let thread = list.threads[0]
        #expect(thread.id == "bmt_a1b2c3d4e5f6")
        #expect(thread.parsedKind == .question)
        #expect(thread.parsedStatus == .circuitBroken)
        #expect(thread.parsedStatus.isCircuitBroken == true)
        #expect(thread.workItemId == "wi_112233445566")
        #expect(thread.targetHostId == "host-studio-01")
        #expect(thread.hopCount == 3)
        #expect(thread.maxHops == 3)
        #expect(thread.effectiveCapabilities == ["read_repo", "run_tests"])
        #expect(thread.circuitBreakReason == "hop_limit_reached")

        let threadGetJSON = #"""
        {
          "thread": {
            "thread_id": "bmt_a1b2c3d4e5f6",
            "subject": "Verify API pagination edge case",
            "kind": "handoff",
            "status": "accepted",
            "initiator_bot_id": "bot-architect",
            "current_owner_bot_id": "bot-reviewer",
            "hop_count": 2,
            "max_hops": 3
          },
          "messages": [
            {
              "message_id": "bmm_000111222333",
              "thread_id": "bmt_a1b2c3d4e5f6",
              "parent_message_id": null,
              "from_bot_id": "bot-architect",
              "to_bot_id": "bot-reviewer",
              "message_kind": "handoff",
              "caller_tier": "manager",
              "body": "Please take over pagination verification.",
              "hop_no": 1,
              "wakes_target": true,
              "wake_suppressed_reason": null,
              "created_at": "2026-12-29T12:00:00Z"
            },
            {
              "message_id": "bmm_000111222334",
              "thread_id": "bmt_a1b2c3d4e5f6",
              "parent_message_id": "bmm_000111222333",
              "from_bot_id": "bot-reviewer",
              "to_bot_id": "bot-architect",
              "message_kind": "reply",
              "caller_tier": "manager",
              "body": "Ack, on it.",
              "hop_no": 2,
              "wakes_target": false,
              "wake_suppressed_reason": "polite_ack_echo",
              "created_at": "2026-12-29T12:01:00Z"
            }
          ]
        }
        """#

        let detail = try JSONDecoder().decode(BotMailThreadGetResult.self, from: Data(threadGetJSON.utf8))
        #expect(detail.supported == true)
        #expect(detail.thread?.parsedKind == .handoff)
        #expect(detail.thread?.parsedStatus == .accepted)
        #expect(detail.messages.count == 2)
        #expect(detail.messages[1].wakesTarget == false)
        #expect(detail.messages[1].parsedWakeSuppressedReason == .politeAckEcho)

        let roomGetJSON = #"""
        {
          "room": {
            "room_id": "bgr_abcdef123456",
            "name": "Release Triage",
            "topic": "Coordinate v2.19 rollout",
            "status": "active",
            "work_item_id": "wi_112233445566",
            "max_wakes_per_message": 2,
            "max_auto_rounds": 6,
            "auto_round_count": 2,
            "created_by": "operator"
          },
          "members": [
            {
              "room_id": "bgr_abcdef123456",
              "bot_id": "bot-architect",
              "name": "Architect",
              "role": "coordinator",
              "muted": false,
              "enabled": true
            },
            {
              "room_id": "bgr_abcdef123456",
              "bot_id": "bot-reviewer",
              "role": "observer",
              "muted": true
            }
          ],
          "messages": [
            {
              "message_id": "bgrm_123456abcdef",
              "room_id": "bgr_abcdef123456",
              "sender_kind": "bot",
              "sender_id": "bot-architect",
              "body": "@bot-reviewer @bot-qa @bot-docs please check release notes",
              "mentions_json": ["bot-reviewer", "bot-qa", "bot-docs"],
              "woken_bots_json": ["bot-reviewer", "bot-qa"],
              "suppressed_bots_json": ["bot-docs"],
              "wake_suppressed_reason": "fanout_capped",
              "round_no": 2,
              "created_at": "2026-12-29T12:02:00Z"
            }
          ]
        }
        """#

        let roomDetail = try JSONDecoder().decode(BotGroupRoomGetResult.self, from: Data(roomGetJSON.utf8))
        #expect(roomDetail.supported == true)
        #expect(roomDetail.room?.roomId == "bgr_abcdef123456")
        #expect(roomDetail.room?.parsedStatus == .active)
        #expect(roomDetail.room?.maxWakesPerMessage == 2)
        #expect(roomDetail.room?.autoRoundCount == 2)
        #expect(roomDetail.members.count == 2)
        #expect(roomDetail.members[0].parsedRole == .coordinator)
        #expect(roomDetail.members[0].displayName == "Architect")
        #expect(roomDetail.members[1].parsedRole == .observer)
        #expect(roomDetail.members[1].displayName == "bot-reviewer")
        #expect(roomDetail.members[1].muted == true)
        #expect(roomDetail.messages.count == 1)
        #expect(roomDetail.messages[0].mentions == ["bot-reviewer", "bot-qa", "bot-docs"])
        #expect(roomDetail.messages[0].wokenBots == ["bot-reviewer", "bot-qa"])
        #expect(roomDetail.messages[0].suppressedBots == ["bot-docs"])
        #expect(roomDetail.messages[0].parsedWakeSuppressedReason == .fanoutCapped)
    }

    @Test("Models gracefully tolerate minimal/unknown fields from older or partial payloads")
    func toleratesMinimalAndUnknownPayloads() throws {
        let minimalThread = try JSONDecoder().decode(
            BotMailThread.self,
            from: Data(#"{"thread_id":"bmt_min","kind":"future_kind","status":"future_status"}"#.utf8)
        )
        #expect(minimalThread.threadId == "bmt_min")
        #expect(minimalThread.parsedKind == .unknown)
        #expect(minimalThread.parsedStatus == .unknown)
        #expect(minimalThread.maxHops == 3)
        #expect(minimalThread.effectiveCapabilities.isEmpty)

        let minimalRoom = try JSONDecoder().decode(
            BotGroupRoom.self,
            from: Data(#"{"room_id":"bgr_min","status":"future_room_state"}"#.utf8)
        )
        #expect(minimalRoom.roomId == "bgr_min")
        #expect(minimalRoom.parsedStatus == .unknown)
        #expect(minimalRoom.maxWakesPerMessage == 2)
        #expect(minimalRoom.maxAutoRounds == 6)

        let minimalMessage = try JSONDecoder().decode(
            BotGroupRoomMessage.self,
            from: Data(#"{"message_id":"bgrm_min","sender_kind":"alien","wake_suppressed_reason":"custom_reason"}"#.utf8)
        )
        #expect(minimalMessage.parsedSenderKind == .unknown)
        #expect(minimalMessage.parsedWakeSuppressedReason == .unknown)
        #expect(minimalMessage.wokenBots.isEmpty)
    }

    // MARK: - 2. SSE Event Parsing (`bot_mail.updated` & `bot_room.message`)

    @Test("SSEEvent and ServerRealtimeEvent parse bot_mail.updated and bot_room.message cleanly")
    func decodesBotCollabSSEEvents() {
        let mailPayload = #"""
        {
          "type": "bot_mail.updated",
          "thread_id": "bmt_1",
          "message_id": "bmm_1",
          "kind": "question",
          "status": "open",
          "from_bot_id": "bot-architect",
          "to_bot_id": "bot-reviewer",
          "work_item_id": "wi_1",
          "wakes_target": true,
          "wake_suppressed_reason": null,
          "updated_at": "2026-12-29T12:00:00Z"
        }
        """#
        let namedMailEvent = SSEEvent(id: "e:1", event: "bot_mail.updated", data: mailPayload)
        let decodedMail = namedMailEvent.decodeBotMailUpdatedEvent()
        #expect(decodedMail?.threadId == "bmt_1")
        #expect(decodedMail?.fromBotId == "bot-architect")
        #expect(decodedMail?.toBotId == "bot-reviewer")
        #expect(decodedMail?.workItemId == "wi_1")
        #expect(decodedMail?.wakesTarget == true)

        if case .botMailUpdated(let realtimeMail) = ServerRealtimeEvent.decode(from: namedMailEvent) {
            #expect(realtimeMail.messageId == "bmm_1")
        } else {
            Issue.record("Expected .botMailUpdated realtime event")
        }

        let roomPayload = #"""
        {
          "type": "bot_room.message",
          "room_id": "bgr_1",
          "message_id": "bgrm_1",
          "sender_kind": "bot",
          "sender_id": "bot-architect",
          "mentions": ["bot-reviewer"],
          "woken_bots": ["bot-reviewer"],
          "suppressed_bots": [],
          "wake_suppressed_reason": null,
          "auto_round_count": 1,
          "created_at": "2026-12-29T12:01:00Z"
        }
        """#
        // Also test default `event: message` envelope routing.
        let envelopeRoomEvent = SSEEvent(id: "e:2", event: "message", data: roomPayload)
        let decodedRoom = envelopeRoomEvent.decodeBotRoomMessageEvent()
        #expect(decodedRoom?.roomId == "bgr_1")
        #expect(decodedRoom?.wokenBots == ["bot-reviewer"])
        #expect(decodedRoom?.autoRoundCount == 1)

        if case .botRoomMessage(let realtimeRoom) = ServerRealtimeEvent.decode(from: envelopeRoomEvent) {
            #expect(realtimeRoom.messageId == "bgrm_1")
        } else {
            Issue.record("Expected .botRoomMessage realtime event")
        }

        // Negative guard: unrelated `message` event without matching `type` must return nil.
        let unrelated = SSEEvent(id: "e:3", event: "message", data: #"{"thread_id":"bmt_999"}"#)
        #expect(unrelated.decodeBotMailUpdatedEvent() == nil)
        #expect(unrelated.decodeBotRoomMessageEvent() == nil)
    }

    // MARK: - 3. Transport Routes & 404/403 Graceful Degradation

    @Test("LooperAPIClient calls frozen bot_mail and bot_rooms endpoints and degrades 404/403 silently on reads")
    func apiClientRoutesAndDegradation() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let capturedPaths = LockedPathRecorder()

        let session = BotCollabMockURLSession { request in
            let path = request.url?.path ?? ""
            capturedPaths.record(path)
            switch path {
            case "/api/v1/bot_mail/threads/list":
                return Self.httpResponse(
                    statusCode: 200,
                    body: #"{"threads":[{"thread_id":"bmt_1","subject":"Check","kind":"question","status":"open","initiator_bot_id":"a","current_owner_bot_id":"b"}],"next_cursor":null}"#,
                    url: request.url!
                )
            case "/api/v1/bot_mail/threads/get":
                return Self.httpResponse(
                    statusCode: 200,
                    body: #"{"thread":{"thread_id":"bmt_1","subject":"Check"},"messages":[{"message_id":"bmm_1","thread_id":"bmt_1","from_bot_id":"a","to_bot_id":"b","message_kind":"question","body":"Hello"}]}"#,
                    url: request.url!
                )
            case "/api/v1/bot_mail/threads/close":
                return Self.httpResponse(
                    statusCode: 200,
                    body: #"{"thread":{"thread_id":"bmt_1","status":"closed"}}"#,
                    url: request.url!
                )
            case "/api/v1/bot_rooms/list":
                return Self.httpResponse(
                    statusCode: 404,
                    body: #"{"status":"error","error":{"code":"not_found","message":"unknown operation"}}"#,
                    url: request.url!
                )
            case "/api/v1/bot_rooms/get":
                return Self.httpResponse(
                    statusCode: 403,
                    body: #"{"status":"error","error":{"code":"forbidden","message":"feature_disabled"}}"#,
                    url: request.url!
                )
            case "/api/v1/bot_rooms/post":
                return Self.httpResponse(
                    statusCode: 200,
                    body: #"{"message":{"message_id":"bgrm_9","room_id":"bgr_1","sender_kind":"operator","sender_id":"operator","body":"@bot-a go"},"woken_bots":["bot-a"],"suppressed_bots":[]}"#,
                    url: request.url!
                )
            default:
                return Self.httpResponse(statusCode: 404, body: "{}", url: request.url!)
            }
        }

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: session)

        let mailList = try await client.listBotMailThreads(botId: "a", status: "open", workItemId: nil, limit: 20, cursor: nil)
        #expect(mailList.supported == true)
        #expect(mailList.threads.count == 1)

        let mailDetail = try await client.getBotMailThread(threadId: "bmt_1")
        #expect(mailDetail.supported == true)
        #expect(mailDetail.messages.count == 1)

        let closed = try await client.closeBotMailThread(threadId: "bmt_1", reason: "done")
        #expect(closed.thread?.parsedStatus == .closed)

        let roomsList = try await client.listBotRooms()
        #expect(roomsList.supported == false)
        #expect(roomsList.rooms.isEmpty)

        let roomDetail = try await client.getBotRoom(roomId: "bgr_1")
        #expect(roomDetail.supported == false)
        #expect(roomDetail.room == nil)

        let postRes = try await client.postBotRoomMessage(roomId: "bgr_1", body: "@bot-a go")
        #expect(postRes.wokenBots == ["bot-a"])

        #expect(capturedPaths.snapshot() == [
            "/api/v1/bot_mail/threads/list",
            "/api/v1/bot_mail/threads/get",
            "/api/v1/bot_mail/threads/close",
            "/api/v1/bot_rooms/list",
            "/api/v1/bot_rooms/get",
            "/api/v1/bot_rooms/post",
        ])
    }

    // MARK: - 4. LooperStore Integration & Read-Only Guard

    @Test("LooperStore refreshes Bot Mail & Rooms, handles SSE updates, and blocks writes on read-only devices")
    @MainActor
    func storeIntegrationAndReadOnlyGuard() async throws {
        let (readOnlyProfile, tokenStore) = try makeProfileAndStore(scope: .readOnly)
        let stubClient = BotCollabStubClient(
            mailThreads: [
                BotMailThread(
                    threadId: "bmt_cb1",
                    subject: "Stuck handoff",
                    kind: "handoff",
                    status: "circuit_broken",
                    initiatorBotId: "bot-a",
                    currentOwnerBotId: "bot-b",
                    hopCount: 3,
                    maxHops: 3
                ),
            ],
            rooms: [
                BotGroupRoom(roomId: "bgr_1", name: "Core Triage", status: "active"),
            ]
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: InMemoryServerProfileStore(profiles: [readOnlyProfile], activeId: readOnlyProfile.id),
            activityDebounceNanoseconds: 0,
            clientFactory: { _, _ in stubClient }
        )

        await store.refreshBotMailThreads()
        await store.refreshBotGroupRooms()

        #expect(store.botMailSupported == true)
        #expect(store.botMailThreads.count == 1)
        #expect(store.circuitBrokenBotMailThreads.count == 1)
        #expect(store.botRoomsSupported == true)
        #expect(store.botGroupRooms.count == 1)

        // Read-only device must reject write mutations locally without crashing.
        let closeResult = await store.closeBotMailThread(store.botMailThreads[0])
        if case .failure(let err) = closeResult {
            #expect(err.isAuthOrPolicyError || err.localizedDescription.isEmpty == false)
        } else {
            Issue.record("Expected read-only device to reject closeBotMailThread")
        }

        let postResult = await store.postBotGroupRoomMessage(roomId: "bgr_1", body: "@bot-a ping")
        if case .failure = postResult {
            // expected
        } else {
            Issue.record("Expected read-only device to reject postBotGroupRoomMessage")
        }

        // SSE event triggers refresh cleanly.
        let beforeMailCount = stubClient.listMailCalls
        let beforeRoomCount = stubClient.listRoomsCalls
        store.handleRealtimeServerEvent(
            SSEEvent(event: "bot_mail.updated", data: #"{"thread_id":"bmt_cb1","status":"open"}"#)
        )
        store.handleRealtimeServerEvent(
            SSEEvent(event: "bot_room.message", data: #"{"room_id":"bgr_1","message_id":"bgrm_2"}"#)
        )
        try await Task.sleep(nanoseconds: 50_000_000)
        #expect(stubClient.listMailCalls > beforeMailCount)
        #expect(stubClient.listRoomsCalls > beforeRoomCount)
    }

    // MARK: - Helpers

    private static func httpResponse(statusCode: Int, body: String, url: URL) -> (Data, URLResponse) {
        let response = HTTPURLResponse(
            url: url,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
        return (Data(body.utf8), response)
    }
}

private final class LockedPathRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var paths: [String] = []

    func record(_ path: String) {
        lock.withLock { paths.append(path) }
    }

    func snapshot() -> [String] {
        lock.withLock { paths }
    }
}

private final class BotCollabMockURLSession: URLSessionProtocol, @unchecked Sendable {
    private let handler: @Sendable (URLRequest) async throws -> (Data, URLResponse)

    init(handler: @escaping @Sendable (URLRequest) async throws -> (Data, URLResponse)) {
        self.handler = handler
    }

    func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        try await handler(request)
    }
}

private final class BotCollabStubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    private let mailThreads: [BotMailThread]
    private let rooms: [BotGroupRoom]
    private var _listMailCalls = 0
    private var _listRoomsCalls = 0

    var listMailCalls: Int { lock.withLock { _listMailCalls } }
    var listRoomsCalls: Int { lock.withLock { _listRoomsCalls } }

    init(mailThreads: [BotMailThread], rooms: [BotGroupRoom]) {
        self.mailThreads = mailThreads
        self.rooms = rooms
    }

    private func emptySnapshot() -> BootstrapSnapshot {
        BootstrapSnapshot(
            serverVersion: "2.19.0",
            serverName: "Studio Mac",
            deviceId: "dev-v219-01",
            eventSeq: "1",
            activeTasks: [],
            pendingGates: [],
            pendingClientRequests: []
        )
    }

    func listBotMailThreads(
        botId: String?,
        status: String?,
        workItemId: String?,
        limit: Int?,
        cursor: String?
    ) async throws -> BotMailThreadsListResult {
        lock.withLock { _listMailCalls += 1 }
        return BotMailThreadsListResult(threads: mailThreads, nextCursor: nil, supported: true)
    }

    func listBotRooms(
        status: String?,
        botId: String?,
        workItemId: String?,
        limit: Int?
    ) async throws -> BotGroupRoomsListResult {
        lock.withLock { _listRoomsCalls += 1 }
        return BotGroupRoomsListResult(rooms: rooms, supported: true)
    }

    // Minimal protocol stubs for unrelated endpoints
    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(deviceId: "dev", deviceToken: "looper_dev_x", scope: .full)
    }
    func fetchBootstrap() async throws -> BootstrapSnapshot { emptySnapshot() }
    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot { emptySnapshot() }
    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        (profile.baseURL, emptySnapshot())
    }
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: taskId, status: "running", group: "in_progress")
    }
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [])
    }
    func fetchHealth() async throws -> ServerHealthSummary {
        ServerHealthSummary(status: "ok", version: "2.19.0")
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
    func disconnect() async throws {}
    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        AsyncThrowingStream { $0.finish() }
    }
}
