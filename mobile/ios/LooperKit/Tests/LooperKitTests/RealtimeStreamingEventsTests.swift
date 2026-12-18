import Foundation
import Testing
@testable import LooperKit

@Suite("Realtime SSE Streaming Events (Thinking, Tool Start, Live Workers & Room Messages)")
struct RealtimeStreamingEventsTests {
    private func makeProfileAndStore(
        token: String = "looper_dev_realtime"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Realtime Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: "dev-rt-01",
            scope: .full
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    @Test("mapManagerReplyEvent decodes answer.thinking and agent.tool.start accurately")
    func decodesThinkingAndToolStartReplyEvents() {
        let thinkingEvent = SSEEvent(
            event: "answer.thinking",
            data: #"{"delta":"Inspecting test suite..."}"#
        )
        let mappedThinking = LooperAPIClient.mapManagerReplyEvent(thinkingEvent)
        #expect(mappedThinking == .thinking(delta: "Inspecting test suite..."))

        let toolStartEvent = SSEEvent(
            event: "agent.tool.start",
            data: #"{"tool_use_id":"toolu_01","name":"Bash","label":"Running swift test"}"#
        )
        let mappedToolStart = LooperAPIClient.mapManagerReplyEvent(toolStartEvent)
        #expect(mappedToolStart == .toolStart(toolUseId: "toolu_01", name: "Bash", label: "Running swift test"))

        // Fallback when label is empty uses tool name
        let fallbackToolStart = SSEEvent(
            event: "agent.tool.start",
            data: #"{"tool_use_id":"toolu_02","name":"Read","label":""}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(fallbackToolStart)
                == .toolStart(toolUseId: "toolu_02", name: "Read", label: "Read")
        )
    }

    @Test("ServerRealtimeEvent decodes live_worker.delta, live_worker.state, and room.message (int & string message_id)")
    func decodesLiveWorkerAndRoomRealtimeEvents() {
        let deltaSSE = SSEEvent(
            id: "ep1:11",
            event: "live_worker.delta",
            data: #"""
            {
              "type": "live_worker.delta",
              "task_id": "t-77",
              "dispatch_id": "disp-1",
              "seat_key": "ios@w1",
              "kind": "tool_start",
              "text": "swift test",
              "meta": {"tool_use_id": "tu-9", "name": "Bash", "label": "Run Swift tests", "seq": 4, "nested": {"ok": true}},
              "ts": "2026-12-18T09:00:01Z"
            }
            """#
        )
        guard case .liveWorkerDelta(let delta) = ServerRealtimeEvent.decode(from: deltaSSE) else {
            Issue.record("Expected .liveWorkerDelta")
            return
        }
        #expect(delta.taskId == "t-77")
        #expect(delta.dispatchId == "disp-1")
        #expect(delta.seatKey == "ios@w1")
        #expect(delta.kind == "tool_start")
        #expect(delta.meta["tool_use_id"]?.stringValue == "tu-9")
        #expect(delta.meta["seq"]?.intValue == 4)

        let stateSSE = SSEEvent(
            id: "ep1:12",
            event: "live_worker.state",
            data: #"""
            {
              "type": "live_worker.state",
              "task_id": "t-77",
              "dispatch_id": "disp-1",
              "seat_key": "ios@w1",
              "state": "idle",
              "review_enabled": true,
              "review_verdict": "approved",
              "ts": "2026-12-18T09:00:02Z"
            }
            """#
        )
        guard case .liveWorkerState(let stateEv) = ServerRealtimeEvent.decode(from: stateSSE) else {
            Issue.record("Expected .liveWorkerState")
            return
        }
        #expect(stateEv.taskId == "t-77")
        #expect(stateEv.dispatchId == "disp-1")
        #expect(stateEv.state == "idle")
        #expect(stateEv.reviewEnabled == true)
        #expect(stateEv.reviewVerdict == "approved")

        let intRoomSSE = SSEEvent(
            id: "ep1:13",
            event: "room.message",
            data: #"""
            {
              "type": "room.message",
              "task_id": "t-77",
              "message_id": 402,
              "sender": "reviewer@r1",
              "kind": "status",
              "body": "LGTM on Swift 6 concurrency",
              "ts": "2026-12-18T09:00:03Z"
            }
            """#
        )
        guard case .roomMessage(let intRoom) = ServerRealtimeEvent.decode(from: intRoomSSE) else {
            Issue.record("Expected .roomMessage with integer message_id")
            return
        }
        #expect(intRoom.taskId == "t-77")
        #expect(intRoom.messageId == "402")
        #expect(intRoom.numericMessageId == 402)
        #expect(intRoom.sender == "reviewer@r1")
        #expect(intRoom.body == "LGTM on Swift 6 concurrency")

        // Also support unnamed event ("message") carrying JSON "type" and string message_id
        let strRoomSSE = SSEEvent(
            id: "ep1:14",
            event: "message",
            data: #"""
            {
              "type": "room.message",
              "task_id": "t-77",
              "message_id": "msg-abc",
              "sender": "operator",
              "body": "Ship it",
              "ts": "2026-12-18T09:00:04Z"
            }
            """#
        )
        guard case .roomMessage(let strRoom) = ServerRealtimeEvent.decode(from: strRoomSSE) else {
            Issue.record("Expected .roomMessage with string message_id")
            return
        }
        #expect(strRoom.messageId == "msg-abc")
        #expect(strRoom.numericMessageId == nil)
        #expect(strRoom.sender == "operator")
        #expect(strRoom.body == "Ship it")
    }

    @Test("LooperStore streams answer.thinking and upgrades agent.tool.start on agent.tool")
    @MainActor
    func storeStreamsThinkingAndToolLifecycle() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let snapshot = BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "ep1:1")
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: snapshot,
            streamedReplyEvents: [
                .turnStarted(canStop: true, canSteer: true),
                .thinking(delta: "Step 1: "),
                .thinking(delta: "check logs."),
                .toolStart(toolUseId: "tu-1", name: "Bash", label: "Checking git status"),
                .tool(name: "Bash", isError: false),
                .toolStart(toolUseId: "tu-2", name: "Grep", label: "Searching SSE"),
                .tool(name: "Grep", isError: true),
                .delta("All "),
                .delta("done."),
                .final(text: "All done.", outcome: "ok"),
            ]
        )

        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { _, _ in stub }
        )
        await store.refreshBootstrap()

        await store.sendMessage(text: "Check status")

        let assistant = store.messages.last(where: { $0.role == .assistant })
        #expect(assistant != nil)
        #expect(assistant?.thinkingText == "Step 1: check logs.")
        #expect(assistant?.content == "All done.")
        #expect(assistant?.isStreaming == false)
        #expect(assistant?.toolActivities.count == 2)
        #expect(assistant?.toolActivities[0] == ChatToolActivity(
            id: "tu-1",
            name: "Bash",
            label: "Checking git status",
            isRunning: false,
            isError: false
        ))
        #expect(assistant?.toolActivities[1] == ChatToolActivity(
            id: "tu-2",
            name: "Grep",
            label: "Searching SSE",
            isRunning: false,
            isError: true
        ))
    }

    @Test("LooperStore dispatches live_worker.delta, live_worker.state, room.message without HTTP refetch and refreshes on task.changed")
    @MainActor
    func storeDispatchesRealtimeLiveWorkerAndRoomEvents() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let snapshot = BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "ep1:1")
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: snapshot,
            serverStreamOutputs: [
                .event(SSEEvent(
                    id: "ep1:2",
                    event: "live_worker.delta",
                    data: #"{"type":"live_worker.delta","task_id":"t-1","dispatch_id":"d-1","seat_key":"coder@w1","kind":"thinking","text":"Analyzing...","meta":{},"ts":"2026-12-18T10:00:00Z"}"#
                )),
                .event(SSEEvent(
                    id: "ep1:3",
                    event: "live_worker.delta",
                    data: #"{"type":"live_worker.delta","task_id":"t-1","dispatch_id":"d-1","seat_key":"coder@w1","kind":"tool_start","text":"pytest","meta":{"tool_use_id":"tu-a","name":"Bash","label":"Running pytest"},"ts":"2026-12-18T10:00:01Z"}"#
                )),
                .event(SSEEvent(
                    id: "ep1:4",
                    event: "live_worker.delta",
                    data: #"{"type":"live_worker.delta","task_id":"t-1","dispatch_id":"d-1","seat_key":"coder@w1","kind":"tool_end","text":"10 passed","meta":{"tool_use_id":"tu-a","name":"Bash","is_error":false},"ts":"2026-12-18T10:00:02Z"}"#
                )),
                .event(SSEEvent(
                    id: "ep1:5",
                    event: "live_worker.delta",
                    data: #"{"type":"live_worker.delta","task_id":"t-1","dispatch_id":"d-1","seat_key":"coder@w1","kind":"assistant","text":"Fixed!","meta":{},"ts":"2026-12-18T10:00:03Z"}"#
                )),
                .event(SSEEvent(
                    id: "ep1:6",
                    event: "live_worker.state",
                    data: #"{"type":"live_worker.state","task_id":"t-1","dispatch_id":"d-1","seat_key":"coder@w1","state":"idle","review_enabled":true,"review_verdict":"approved","ts":"2026-12-18T10:00:04Z"}"#
                )),
                .event(SSEEvent(
                    id: "ep1:7",
                    event: "room.message",
                    data: #"{"type":"room.message","task_id":"t-1","message_id":99,"sender":"coder@w1","kind":"status","body":"Ready for merge","ts":"2026-12-18T10:00:05Z"}"#
                )),
            ]
        )

        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 5_000_000,
            clientFactory: { _, _ in stub }
        )

        // Seed cached live workers snapshot before streaming updates
        store.cacheLiveWorkersResponse(
            LiveWorkersListResponse(
                taskId: "t-1",
                reviewEnabled: false,
                workers: [
                    LiveWorkerSummary(
                        dispatchId: "d-1",
                        taskId: "t-1",
                        seatKey: "coder@w1",
                        state: "working"
                    ),
                ]
            )
        )

        await store.refreshBootstrap()
        let bootstrapCountAfterInit = stub.bootstrapCallCount

        // Allow SSE stream task to drain
        try await Task.sleep(nanoseconds: 50_000_000)

        // Zero extra bootstrap HTTP calls for live_worker.* / room.message!
        #expect(stub.bootstrapCallCount == bootstrapCountAfterInit)

        let buffer = store.liveWorkerBuffers["d-1"]
        #expect(buffer != nil)
        #expect(buffer?.thinkingText == "Analyzing...")
        #expect(buffer?.assistantText == "Fixed!")
        #expect(buffer?.activeTools.count == 1)
        #expect(buffer?.activeTools[0].isRunning == false)
        #expect(buffer?.activeTools[0].isError == false)

        let updatedList = store.liveWorkersByTaskId["t-1"]
        #expect(updatedList?.reviewEnabled == true)
        #expect(updatedList?.workers.first?.state == "idle")
        #expect(updatedList?.workers.first?.reviewVerdict == "approved")

        let roomMsgs = store.liveRoomMessagesByTaskId["t-1"] ?? []
        #expect(roomMsgs.count == 1)
        #expect(roomMsgs[0].id == 99)
        #expect(roomMsgs[0].senderSeat == "coder@w1")
        #expect(roomMsgs[0].body == "Ready for merge")

        // task.changed triggers debounced bootstrap refresh
        store.handleRealtimeServerEvent(
            SSEEvent(event: "task.changed", data: #"{"type":"task.changed","task_id":"t-1"}"#)
        )
        #expect(store.taskChangedRevision == 1)
        try await Task.sleep(nanoseconds: 40_000_000)
        #expect(stub.bootstrapCallCount == bootstrapCountAfterInit + 1)
    }
}
