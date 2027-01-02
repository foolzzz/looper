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

        // agent.tool preserves optional tool_use_id for exact concurrent merge
        let toolWithId = SSEEvent(
            event: "agent.tool",
            data: #"{"tool_use_id":"toolu_01","name":"Bash","is_error":true}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(toolWithId)
                == .tool(toolUseId: "toolu_01", name: "Bash", isError: true)
        )

        let toolWithoutId = SSEEvent(
            event: "agent.tool",
            data: #"{"name":"Read","is_error":false}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(toolWithoutId)
                == .tool(toolUseId: nil, name: "Read", isError: false)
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

    @Test("Concurrent same-name tools with distinct tool_use_id merge out of order into exact chips with zero duplicates")
    @MainActor
    func concurrentSameNameToolsMergeByExactToolUseId() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let snapshot = BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "ep1:1")
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: snapshot,
            streamedReplyEvents: [
                .turnStarted(canStop: true, canSteer: true),
                .toolStart(toolUseId: "tu-bash-1", name: "Bash", label: "Run lint"),
                .toolStart(toolUseId: "tu-bash-2", name: "Bash", label: "Run unit tests"),
                // First tool finishes FIRST (out of LIFO order) with error
                .tool(toolUseId: "tu-bash-1", name: "Bash", isError: true),
                // Second tool finishes SECOND without error
                .tool(toolUseId: "tu-bash-2", name: "Bash", isError: false),
                .final(text: "Done", outcome: "ok"),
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

        await store.sendMessage(text: "Run checks in parallel")

        let assistant = store.messages.last(where: { $0.role == .assistant })
        #expect(assistant?.toolActivities.count == 2)
        #expect(assistant?.toolActivities[0] == ChatToolActivity(
            id: "tu-bash-1",
            name: "Bash",
            label: "Run lint",
            isRunning: false,
            isError: true
        ))
        #expect(assistant?.toolActivities[1] == ChatToolActivity(
            id: "tu-bash-2",
            name: "Bash",
            label: "Run unit tests",
            isRunning: false,
            isError: false
        ))
    }

    @Test("Thinking and live worker stream buffers ignore empty deltas and cap trailing window at 32,000 chars")
    @MainActor
    func streamBuffersIgnoreEmptyAndCapAt32kChars() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let snapshot = BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "ep1:1")
        let chunkA = String(repeating: "a", count: 20_000)
        let chunkB = String(repeating: "b", count: 20_000)
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: snapshot,
            streamedReplyEvents: [
                .thinking(delta: ""),
                .thinking(delta: chunkA),
                .thinking(delta: ""),
                .thinking(delta: chunkB),
                .final(text: "Bounded", outcome: "ok"),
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
        await store.sendMessage(text: "Long thought")

        let assistant = store.messages.last(where: { $0.role == .assistant })
        #expect(assistant?.thinkingText.count == LiveWorkerStreamBuffer.maxBufferedTextCharacters)
        #expect(assistant?.thinkingText.hasPrefix("…\n") == true)
        #expect(assistant?.thinkingText.hasSuffix(String(repeating: "b", count: 100)) == true)

        var buffer = LiveWorkerStreamBuffer(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1")
        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "thinking", text: ""))
        #expect(buffer.thinkingText.isEmpty)
        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "assistant", text: ""))
        #expect(buffer.assistantText.isEmpty)
        #expect(buffer.liveEvents.isEmpty)

        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "thinking", text: chunkA))
        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "thinking", text: chunkB))
        #expect(buffer.thinkingText.count == LiveWorkerStreamBuffer.maxBufferedTextCharacters)
        #expect(buffer.thinkingText.hasPrefix("…\n") == true)

        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "assistant", text: chunkA))
        buffer.apply(LiveWorkerDeltaEvent(taskId: "t-1", dispatchId: "d-1", seatKey: "coder@w1", kind: "assistant", text: chunkB))
        #expect(buffer.assistantText.count == LiveWorkerStreamBuffer.maxBufferedTextCharacters)
        #expect(buffer.assistantText.hasPrefix("…\n") == true)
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

        // Wait (up to 2.0s in 20ms increments) for the SSE stream task to drain all 6 frames
        for _ in 0 ..< 100 {
            if store.liveRoomMessagesByTaskId["t-1"]?.count == 1
                && store.liveWorkersByTaskId["t-1"]?.workers.first?.state == "idle"
                && store.liveWorkerBuffers["d-1"]?.assistantText == "Fixed!" {
                break
            }
            try await Task.sleep(nanoseconds: 20_000_000)
        }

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
        for _ in 0 ..< 100 {
            if stub.bootstrapCallCount >= bootstrapCountAfterInit + 1 {
                break
            }
            try await Task.sleep(nanoseconds: 20_000_000)
        }
        #expect(stub.bootstrapCallCount == bootstrapCountAfterInit + 1)
    }

    @Test("ServerRealtimeEvent unwraps business event types from /api/mobile/events activity envelopes and preserves generic activity fallback")
    func unwrapsBusinessEventsFromActivityEnvelope() {
        // 1. live_worker.delta wrapped in event: activity (actual /api/mobile/events wire format)
        let wrappedDelta = SSEEvent(
            id: "ep2:10",
            event: "activity",
            data: #"""
            {
              "task_id": "t-90",
              "type": "live_worker.delta",
              "dispatch_id": "disp-90",
              "seat_key": "ios@w1",
              "kind": "assistant",
              "text": "Patched SSE decoder"
            }
            """#
        )
        guard case .liveWorkerDelta(let delta) = ServerRealtimeEvent.decode(from: wrappedDelta) else {
            Issue.record("Expected .liveWorkerDelta unwrapped from event: activity")
            return
        }
        #expect(delta.taskId == "t-90")
        #expect(delta.dispatchId == "disp-90")
        #expect(delta.text == "Patched SSE decoder")

        // 2. work_item.updated wrapped in event: activity
        let wrappedWorkItem = SSEEvent(
            id: "ep2:11",
            event: "activity",
            data: #"{"task_id":"*","type":"work_item.updated","item_id":"wi-5","status":"needs_you"}"#
        )
        guard case .workItemUpdated(let workItemEv) = ServerRealtimeEvent.decode(from: wrappedWorkItem) else {
            Issue.record("Expected .workItemUpdated unwrapped from event: activity")
            return
        }
        #expect(workItemEv.itemId == "wi-5")

        // 3. bot_room.message wrapped in event: activity
        let wrappedBotRoom = SSEEvent(
            id: "ep2:12",
            event: "activity",
            data: #"{"task_id":"*","type":"bot_room.message","room_id":"room-1","message_id":"msg-9"}"#
        )
        guard case .botRoomMessage(let botRoomEv) = ServerRealtimeEvent.decode(from: wrappedBotRoom) else {
            Issue.record("Expected .botRoomMessage unwrapped from event: activity")
            return
        }
        #expect(botRoomEv.roomId == "room-1")

        // 4. dashboard.task_board.updated wrapped in event: activity
        let wrappedBoard = SSEEvent(
            id: "ep2:13",
            event: "activity",
            data: #"{"task_id":"t-90","type":"dashboard.task_board.updated","next_column":"in_progress"}"#
        )
        guard case .taskBoardUpdated(let boardEv) = ServerRealtimeEvent.decode(from: wrappedBoard) else {
            Issue.record("Expected .taskBoardUpdated unwrapped from event: activity")
            return
        }
        #expect(boardEv.taskId == "t-90")

        // 5. task.changed wrapped in event: activity
        let wrappedTaskChanged = SSEEvent(
            id: "ep2:14",
            event: "activity",
            data: #"{"task_id":"t-90","type":"task.changed"}"#
        )
        #expect(ServerRealtimeEvent.decode(from: wrappedTaskChanged) == .taskChanged)

        // 6. Generic activity frames (no type, type=activity, or generic task.activity) remain .activity
        let plainActivity = SSEEvent(
            id: "ep2:15",
            event: "activity",
            data: #"{"task_id":"t-90","kind":"progress","summary":"Compiling"}"#
        )
        #expect(ServerRealtimeEvent.decode(from: plainActivity) == .activity)

        let genericTaskActivity = SSEEvent(
            id: "ep2:16",
            event: "activity",
            data: #"{"task_id":"t-90","type":"task.activity","summary":"Step finished"}"#
        )
        #expect(ServerRealtimeEvent.decode(from: genericTaskActivity) == .activity)
    }

    @MainActor
    @Test("LooperStore dispatches activity-wrapped business SSE frames to dedicated handlers without spurious bootstrap refetch")
    func storeDispatchesActivityWrappedBusinessEvents() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.20.1", eventSeq: "ep3:0")
        )

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 5_000_000,
            clientFactory: { _, _ in stub }
        )
        let baselineBootstrap = stub.bootstrapCallCount

        // Wrapped live_worker.delta updates liveWorkerBuffers in place with zero bootstrap calls
        store.handleRealtimeServerEvent(
            SSEEvent(
                id: "ep3:1",
                event: "activity",
                data: #"{"task_id":"t-1","type":"live_worker.delta","dispatch_id":"d-wrap","seat_key":"ios@w1","kind":"assistant","text":"Streaming chunk"}"#
            )
        )
        #expect(store.liveWorkerBuffers["d-wrap"]?.assistantText == "Streaming chunk")
        #expect(stub.bootstrapCallCount == baselineBootstrap)

        // Wrapped work_item.updated marks workItemsSupported and schedules dedicated refresh
        store.handleRealtimeServerEvent(
            SSEEvent(
                id: "ep3:2",
                event: "activity",
                data: #"{"task_id":"*","type":"work_item.updated","item_id":"wi-wrap","status":"needs_you"}"#
            )
        )
        #expect(store.workItemsSupported == true)

        // Wrapped bot_room.message marks botRoomsSupported
        store.handleRealtimeServerEvent(
            SSEEvent(
                id: "ep3:3",
                event: "activity",
                data: #"{"task_id":"*","type":"bot_room.message","room_id":"room-wrap","message_id":"m-1"}"#
            )
        )
        #expect(store.botRoomsSupported == true)

        // Wrapped dashboard.task_board.updated marks taskBoardSupported
        store.handleRealtimeServerEvent(
            SSEEvent(
                id: "ep3:4",
                event: "activity",
                data: #"{"task_id":"t-1","type":"dashboard.task_board.updated","next_column":"done"}"#
            )
        )
        #expect(store.taskBoardSupported == true)
    }

    @MainActor
    @Test("SSEStreamClient parses raw /api/mobile/events outer activity envelopes across connect, disconnect replay, and resync_required")
    func sseStreamClientConnectDisconnectReplayActivityEnvelopesIntoStore() async throws {
        let connection1Wire = """
        id: ep9:2
        event: activity
        data: {"task_id":"t-e2e","type":"live_worker.delta","dispatch_id":"d-e2e","seat_key":"ios@w1","kind":"thinking","text":"Inspecting wire format","meta":{},"ts":"2027-01-01T10:00:00Z"}

        id: ep9:3
        event: activity
        data: {"task_id":"t-e2e","type":"live_worker.delta","dispatch_id":"d-e2e","seat_key":"ios@w1","kind":"assistant","text":"Ready to patch","meta":{},"ts":"2027-01-01T10:00:01Z"}


        """

        let connection2ReplayWire = """
        id: ep9:4
        event: activity
        data: {"task_id":"t-e2e","type":"live_worker.state","dispatch_id":"d-e2e","seat_key":"ios@w1","state":"idle","review_enabled":true,"review_verdict":"approved","ts":"2027-01-01T10:00:02Z"}

        id: ep9:5
        event: activity
        data: {"task_id":"t-e2e","type":"room.message","message_id":501,"sender":"ios@w1","kind":"status","body":"Replay delivered","ts":"2027-01-01T10:00:03Z"}

        id: ep9:6
        event: activity
        data: {"task_id":"t-e2e","type":"task.changed"}


        """

        let connection3ResyncWire = """
        event: resync_required
        data: {"reason":"stale_or_restarted","current_id":"ep10:1"}


        """

        let transport = MockSSETransport(scriptedStreams: [
            [Data(connection1Wire.utf8)],
            [Data(connection2ReplayWire.utf8)],
            [Data(connection3ResyncWire.utf8)],
        ])
        let sseClient = SSEStreamClient(
            transport: transport,
            reconnectPolicy: SSEReconnectPolicy(initialDelaySeconds: 0.01, maxDelaySeconds: 0.02, multiplier: 1.0, maxAttempts: 3),
            sleep: { _ in }
        )

        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let stub = StubLooperClient(
            deviceId: profile.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.20.1", eventSeq: "ep9:1")
        )
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 5_000_000,
            clientFactory: { _, _ in stub }
        )
        store.cacheLiveWorkersResponse(
            LiveWorkersListResponse(
                taskId: "t-e2e",
                reviewEnabled: false,
                workers: [
                    LiveWorkerSummary(dispatchId: "d-e2e", taskId: "t-e2e", seatKey: "ios@w1", state: "working"),
                ]
            )
        )
        let baselineBootstrap = stub.bootstrapCallCount

        var sawResyncReason: String?
        let stream = sseClient.stream(initialLastEventId: "ep9:1", reconnectOnEOF: true) { lastEventId in
            var req = URLRequest(url: URL(string: "https://looper.example.com/api/mobile/events")!)
            if let lastEventId {
                req.setValue(lastEventId, forHTTPHeaderField: "Last-Event-ID")
            }
            return req
        }

        for try await output in stream {
            switch output {
            case .event(let frame):
                #expect(frame.event == "activity")
                store.handleRealtimeServerEvent(frame)
                if frame.id == "ep9:5" {
                    // Zero spurious bootstrap refetches for live_worker.* and room.message frames
                    #expect(stub.bootstrapCallCount == baselineBootstrap)
                }
            case .resyncRequired(let reason):
                sawResyncReason = reason
                break
            case .reconnecting:
                continue
            }
            if sawResyncReason != nil {
                break
            }
        }

        // Verify exact Last-Event-ID progression across initial connect + two reconnects
        #expect(transport.requests.count == 3)
        #expect(transport.requests[0].value(forHTTPHeaderField: "Last-Event-ID") == "ep9:1")
        #expect(transport.requests[1].value(forHTTPHeaderField: "Last-Event-ID") == "ep9:3")
        #expect(transport.requests[2].value(forHTTPHeaderField: "Last-Event-ID") == "ep9:6")
        #expect(sawResyncReason == "stale_or_restarted")

        // Verify in-place state updates from outer `event: activity` envelopes
        #expect(store.liveWorkerBuffers["d-e2e"]?.thinkingText == "Inspecting wire format")
        #expect(store.liveWorkerBuffers["d-e2e"]?.assistantText == "Ready to patch")
        #expect(store.liveWorkersByTaskId["t-e2e"]?.workers.first?.state == "idle")
        #expect(store.liveWorkersByTaskId["t-e2e"]?.workers.first?.reviewVerdict == "approved")
        #expect(store.liveRoomMessagesByTaskId["t-e2e"]?.count == 1)
        #expect(store.liveRoomMessagesByTaskId["t-e2e"]?.first?.body == "Replay delivered")
        #expect(store.taskChangedRevision == 1)

        // task.changed triggers exactly one debounced bootstrap refresh
        for _ in 0 ..< 100 {
            if stub.bootstrapCallCount >= baselineBootstrap + 1 {
                break
            }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(stub.bootstrapCallCount == baselineBootstrap + 1)
    }
}
