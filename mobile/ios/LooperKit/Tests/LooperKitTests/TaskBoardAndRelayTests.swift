import Foundation
import Testing
@testable import LooperKit

@Suite("v2.20.1 Track D — Unified Task Board, 1-Tap Needs You, Mid-Turn Steer & Magpie Trace Summary")
struct TaskBoardAndRelayTests {
    private final class StubURLSession: URLSessionProtocol, @unchecked Sendable {
        let handler: @Sendable (URLRequest) throws -> (Data, HTTPURLResponse)

        init(handler: @escaping @Sendable (URLRequest) throws -> (Data, HTTPURLResponse)) {
            self.handler = handler
        }

        func data(for request: URLRequest) async throws -> (Data, URLResponse) {
            try handler(request)
        }
    }

    private final class RecorderBox: @unchecked Sendable {
        private let lock = NSLock()
        private var items: [(path: String, body: String)] = []

        func append(path: String, body: String) {
            lock.lock()
            items.append((path, body))
            lock.unlock()
        }

        var entries: [(path: String, body: String)] {
            lock.lock()
            defer { lock.unlock() }
            return items
        }
    }

    private final class InMemoryProfileStore: ServerProfileStore, @unchecked Sendable {
        var profiles: [ServerProfile]
        var activeId: UUID?

        init(profiles: [ServerProfile] = []) {
            self.profiles = profiles
            self.activeId = profiles.first?.id
        }

        func loadProfiles() -> [ServerProfile] { profiles }
        func saveProfiles(_ profiles: [ServerProfile]) { self.profiles = profiles }
        func loadActiveServerId() -> UUID? { activeId }
        func saveActiveServerId(_ id: UUID?) { activeId = id }
    }

    private func makeProfileAndStore(
        deviceId: String = "dev-v2201-ios",
        scope: DeviceScope = .full,
        token: String = "looper_dev_v2201trackd"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Workstation Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: deviceId,
            scope: scope
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    private func makeHTTPResponse(url: URL, statusCode: Int) -> HTTPURLResponse {
        HTTPURLResponse(
            url: url,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
    }

    // MARK: - 1. Model Decoding & Column Display Ordering

    @Test("TaskBoardResponse decodes full payload with active workers, PR/CI, diff badge, and 1-tap Needs You")
    func decodesFullTaskBoardPayload() throws {
        let json = #"""
        {
          "columns": {
            "needs_you": 1,
            "in_progress": 1,
            "waiting": 0,
            "planned": 1,
            "done": 1
          },
          "items": [
            {
              "task_id": "task-ny-1",
              "work_item_id": "wi_ny_1",
              "title": "Approve schema rollout",
              "status": "waiting_user",
              "board_column": "needs_you",
              "project_tag": "core",
              "bot_tag": "architect",
              "manager_id": "bot-architect",
              "active_workers": [],
              "pr_status": {
                "number": 2725,
                "title": "feat: unified dashboard",
                "state": "open",
                "ci_status": "pass",
                "url": "https://github.com/example/repo/pull/2725"
              },
              "diff_changed_files": 4,
              "needs_you": {
                "item_id": "wi_ny_1",
                "ask_id": "ask_rollout",
                "question": "Proceed with staged rollout?",
                "recommended_index": 0,
                "expected_version": 3,
                "options": [
                  { "key": "approve", "label": "Approve staged rollout", "description": "Starts with 10% canary" },
                  { "key": "defer", "label": "Defer to tomorrow" }
                ]
              },
              "elapsed_seconds": 185,
              "cost_usd": 0.42
            },
            {
              "task_id": "task-run-1",
              "title": "Build iOS relay views",
              "status": "running",
              "board_column": "in_progress",
              "project_tag": "mobile",
              "bot_tag": "ios-bot",
              "active_workers": [
                {
                  "dispatch_id": "disp-1",
                  "role": "coder",
                  "label": "Coder #1",
                  "state": "working",
                  "tool_name": "rg_search",
                  "args_summary": "TaskBoardModels",
                  "elapsed_seconds": 14
                }
              ],
              "diff_changed_files": 2,
              "elapsed_seconds": 95,
              "cost_usd": 0.19
            }
          ]
        }
        """#

        let decoded = try JSONDecoder().decode(TaskBoardResponse.self, from: Data(json.utf8))
        #expect(decoded.supported == true)
        #expect(decoded.columns.needsYou == 1)
        #expect(decoded.columns.inProgress == 1)
        #expect(decoded.columns.planned == 1)
        #expect(decoded.columns.done == 1)
        #expect(TaskBoardColumn.displayOrder == [.needsYou, .inProgress, .waiting, .planned, .done])

        #expect(decoded.items.count == 2)
        let first = decoded.items[0]
        #expect(first.column == .needsYou)
        #expect(first.diffChangedFiles == 4)
        #expect(first.prStatus?.number == 2725)
        #expect(first.prStatus?.ciStatus == "pass")
        #expect(first.needsYou?.itemId == "wi_ny_1")
        #expect(first.needsYou?.options.count == 2)
        #expect(first.needsYou?.options[0].isRecommended == true)
        #expect(first.needsYou?.options[1].isRecommended == false)
        #expect(first.needsYou?.recommendedOption?.key == "approve")

        let second = decoded.items[1]
        #expect(second.column == .inProgress)
        #expect(second.activeWorkers.count == 1)
        #expect(second.activeWorkers[0].microStatusText == "rg_search · TaskBoardModels · 14s")
    }

    @Test("TaskBoardItem and LLMTraceSummarySnapshot tolerate minimal/partial payloads from older servers")
    func toleratesMinimalPayloads() throws {
        let minimalBoard = try JSONDecoder().decode(
            TaskBoardResponse.self,
            from: Data(#"{"items":[{"task_id":"t-min","name":"Legacy Task","status":"completed"}]}"#.utf8)
        )
        #expect(minimalBoard.supported == true)
        #expect(minimalBoard.items.count == 1)
        #expect(minimalBoard.items[0].title == "Legacy Task")
        #expect(minimalBoard.items[0].column == .done)
        #expect(minimalBoard.columns.done == 1)

        let waterfallJSON = #"""
        {
          "task_id": "t-trace-1",
          "total_duration_ms": 4200,
          "lanes": [
            {
              "agent_id": "worker-1",
              "role": "coder",
              "label": "Coder",
              "spans": [
                {
                  "request_id": 101,
                  "turn_index": 1,
                  "duration_ms": 1800,
                  "model": "test-model-a",
                  "has_error": false,
                  "input_tokens": 1000,
                  "output_tokens": 300,
                  "cache_read_tokens": 4000,
                  "cache_write_tokens": 0,
                  "cost_usd": 0.012
                },
                {
                  "request_id": 102,
                  "turn_index": 2,
                  "duration_ms": 2100,
                  "model": "test-model-a",
                  "has_error": true,
                  "input_tokens": 500,
                  "output_tokens": 100,
                  "cache_read_tokens": 4500,
                  "cache_write_tokens": 0,
                  "cost_usd": 0.008
                }
              ]
            }
          ],
          "dedup_stats": {
            "logical_bytes": 100000,
            "compressed_bytes": 15000,
            "saving_ratio": 0.85
          }
        }
        """#
        let waterfall = try JSONDecoder().decode(LLMTraceWaterfallResponse.self, from: Data(waterfallJSON.utf8))
        let detailJSON = #"""
        {
          "request": {
            "system_blocks": [
              { "type": "text", "text": "You are a helpful engineering assistant." }
            ],
            "cache": { "hit_ratio": 0.85 },
            "body_sanitized": true
          }
        }
        """#
        let preview = try JSONDecoder().decode(LLMTraceRequestDetailPreview.self, from: Data(detailJSON.utf8))
        let summary = LLMTraceSummarySnapshot.from(waterfall: waterfall, latestPreview: preview)

        #expect(summary.taskId == "t-trace-1")
        #expect(summary.turnCount == 2)
        #expect(summary.errorTurnCount == 1)
        #expect(summary.totalInputTokens == 1500)
        #expect(summary.totalOutputTokens == 400)
        #expect(summary.totalCacheReadTokens == 8500)
        #expect(abs(summary.cacheHitRatio - 0.85) < 0.001)
        #expect(summary.totalCostUsd != nil && abs(summary.totalCostUsd! - 0.020) < 0.0001)
        #expect(summary.dedupSavingRatio == 0.85)
        #expect(summary.latestModel == "test-model-a")
        #expect(summary.latestSystemPromptPreview == "You are a helpful engineering assistant.")
        #expect(summary.latestRequestId == 102)
    }

    // MARK: - 2. SSE Event Parsing (`dashboard.task_board.updated`)

    @Test("SSEEvent and ServerRealtimeEvent decode dashboard.task_board.updated frames")
    func decodesTaskBoardUpdatedSSEEvent() {
        let payload = #"""
        {
          "type": "dashboard.task_board.updated",
          "task_id": "task-42",
          "prev_column": "needs_you",
          "next_column": "in_progress",
          "needs_you_count": 0,
          "active_worker_count": 2,
          "ts": "2027-01-01T00:00:00Z"
        }
        """#

        let named = SSEEvent(id: "ev-99", event: "dashboard.task_board.updated", data: payload)
        let decoded = named.decodeTaskBoardUpdatedEvent()
        #expect(decoded?.taskId == "task-42")
        #expect(decoded?.prevColumn == .needsYou)
        #expect(decoded?.nextColumn == .inProgress)
        #expect(decoded?.needsYouCount == 0)
        #expect(decoded?.activeWorkerCount == 2)

        if case .taskBoardUpdated(let rt) = ServerRealtimeEvent.decode(from: named) {
            #expect(rt.taskId == "task-42")
            #expect(rt.nextColumn == .inProgress)
        } else {
            Issue.record("Expected .taskBoardUpdated event")
        }

        let enveloped = SSEEvent(id: "ev-100", event: "message", data: payload)
        if case .taskBoardUpdated(let rt2) = ServerRealtimeEvent.decode(from: enveloped) {
            #expect(rt2.taskId == "task-42")
        } else {
            Issue.record("Expected enveloped .taskBoardUpdated event")
        }
    }

    // MARK: - 3. LooperAPIClient Wire Tests & Graceful Degradation

    @Test("LooperAPIClient calls task_board, work_items/answer, live_workers/send (steer vs queue), and llm_traces with 404 fallback")
    func apiClientWireAndFallbackTests() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let recorder = RecorderBox()

        let session = StubURLSession { request in
            let url = request.url!
            let path = url.path
            let bodyText = request.httpBody.flatMap { String(data: $0, encoding: .utf8) } ?? ""
            recorder.append(path: path, body: bodyText)

            switch path {
            case "/api/v1/dashboard/task_board":
                let data = Data(#"{"columns":{"needs_you":0,"in_progress":1,"waiting":0,"planned":0,"done":0},"items":[{"task_id":"t-1","title":"Active task","status":"running","board_column":"in_progress"}]}"#.utf8)
                return (data, makeHTTPResponse(url: url, statusCode: 200))
            case "/api/v1/work_items/answer":
                let data = Data(#"{"item":{"item_id":"wi-1","title":"Approve","status":"in_progress","version":2},"woke":true}"#.utf8)
                return (data, makeHTTPResponse(url: url, statusCode: 200))
            case "/api/v1/live_workers/send":
                let isQueue = bodyText.contains(#""delivery":"queue""#)
                let mode = isQueue ? "queue" : "steer"
                let data = Data(#"{"task_id":"t-1","to":"disp-1","matched_dispatches":["disp-1"],"delivery_mode":"\#(mode)","interrupt_status":"ok","message_id":77}"#.utf8)
                return (data, makeHTTPResponse(url: url, statusCode: 200))
            case "/api/v1/llm_traces/waterfall":
                let data = Data(#"{"task_id":"t-1","lanes":[{"agent_id":"w1","role":"coder","label":"Coder","spans":[{"request_id":55,"turn_index":1,"model":"m1","input_tokens":200,"output_tokens":50,"cache_read_tokens":800}]}]}"#.utf8)
                return (data, makeHTTPResponse(url: url, statusCode: 200))
            case "/api/v1/llm_traces/request_detail":
                let data = Data(#"{"request":{"system_blocks":["System instructions preview."],"body_sanitized":true}}"#.utf8)
                return (data, makeHTTPResponse(url: url, statusCode: 200))
            default:
                return (Data(#"{"error":{"code":"not_found","message":"Not found"}}"#.utf8), makeHTTPResponse(url: url, statusCode: 404))
            }
        }

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: session)

        let board = try await client.fetchTaskBoard(projectId: nil, botId: nil, needsYouOnly: nil, includeDone: true, search: nil, limit: 50)
        #expect(board.supported == true)
        #expect(board.items.count == 1)
        #expect(board.items[0].taskId == "t-1")

        let answer = try await client.submitNeedsYouDecision(itemId: "wi-1", askId: "ask-1", choiceId: "approve", note: nil, expectedVersion: 1)
        #expect(answer.woke == true)
        #expect(answer.item.itemId == "wi-1")

        let steerReceipt = try await client.sendMidTurnSteer(taskId: "t-1", dispatchId: "disp-1", message: "Focus on tests", deliveryMode: .steer)
        #expect(steerReceipt.deliveryMode == .steer)
        #expect(steerReceipt.messageId == 77)

        let queueReceipt = try await client.sendMidTurnSteer(taskId: "t-1", dispatchId: "disp-1", message: "Then lint", deliveryMode: .queued)
        #expect(queueReceipt.deliveryMode == .queued)

        let traceResult = await client.fetchTaskTraceSummary(taskId: "t-1")
        if case .available(let trace) = traceResult {
            #expect(trace.turnCount == 1)
            #expect(abs(trace.cacheHitRatio - 0.8) < 0.001)
            #expect(trace.latestSystemPromptPreview == "System instructions preview.")
        } else {
            Issue.record("Expected .available Magpie trace summary")
        }

        // Verify 404 fallback on older server (< 2.20.1)
        let legacySession = StubURLSession { request in
            let url = request.url!
            return (Data(#"{"error":{"code":"not_found","message":"Unknown route"}}"#.utf8), makeHTTPResponse(url: url, statusCode: 404))
        }
        let legacyClient = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: legacySession)
        let legacyBoard = try await legacyClient.fetchTaskBoard()
        #expect(legacyBoard.supported == false)
        let legacyTrace = await legacyClient.fetchTaskTraceSummary(taskId: "t-1")
        #expect(legacyTrace.isUnsupported == true)
    }

    // MARK: - 4. LooperStore Fallback, Optimistic 1-Tap Resolution & Read-Only Guards

    @MainActor
    @Test("LooperStore synthesizes fallback board on < 2.20.1 server, handles optimistic 1-tap Needs You, and enforces read-only guard")
    func storeFallbackOptimisticAndReadOnlyTests() async throws {
        let (profile, tokenStore) = try makeProfileAndStore(scope: .full)
        let profileStore = InMemoryProfileStore(profiles: [profile])

        // 1. Legacy 404 server -> fallback synthesis from workbenchTasks + workItems
        let legacySession = StubURLSession { request in
            let url = request.url!
            return (Data(#"{"error":{"code":"not_found","message":"Not found"}}"#.utf8), makeHTTPResponse(url: url, statusCode: 404))
        }
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { p, ts in LooperAPIClient(profile: p, tokenStore: ts, session: legacySession) }
        )
        store.snapshot = BootstrapSnapshot(
            serverVersion: "2.20.0",
            serverName: "Mac",
            eventSeq: "1",
            activeTasks: [
                TaskSummary(taskId: "task-legacy-1", name: "Legacy Running", status: "running", group: "in_progress"),
                TaskSummary(taskId: "task-legacy-2", name: "Legacy Done", status: "completed", group: "done"),
            ],
            pendingGates: [],
            pendingClientRequests: []
        )
        await store.refreshTaskBoard()
        #expect(store.taskBoardSupported == false)
        #expect(store.taskBoardUsingFallback == true)
        #expect(store.taskBoardItems.count == 2)
        #expect(store.taskBoardColumnCounts.inProgress == 1)
        #expect(store.taskBoardColumnCounts.done == 1)

        // 2. Read-only device guard on 1-tap Needs You & Mid-Turn Steer
        let (roProfile, roTokenStore) = try makeProfileAndStore(deviceId: "dev-ro", scope: .readOnly)
        let roStore = LooperStore(
            tokenStore: roTokenStore,
            profileStore: InMemoryProfileStore(profiles: [roProfile]),
            activityDebounceNanoseconds: 0,
            clientFactory: { p, ts in LooperAPIClient(profile: p, tokenStore: ts, session: legacySession) }
        )
        let nyItem = TaskBoardItem(
            taskId: "t-ro",
            workItemId: "wi-ro",
            title: "Needs Approval",
            status: "waiting_user",
            column: .needsYou,
            needsYou: TaskBoardNeedsYouAction(
                itemId: "wi-ro",
                askId: "ask-1",
                question: "Approve?",
                options: [TaskBoardNeedsYouOption(key: "yes", label: "Yes", isRecommended: true)]
            )
        )
        let roResult = await roStore.submitNeedsYouDecision(item: nyItem, choiceId: "yes")
        if case .failure(let err) = roResult {
            if case .deviceReadOnly = err {
                // expected
            } else {
                Issue.record("Expected .deviceReadOnly, got \(err)")
            }
        } else {
            Issue.record("Expected read-only failure on submitNeedsYouDecision")
        }

        do {
            _ = try await roStore.sendMidTurnSteer(taskId: "t-ro", dispatchId: "d-1", message: "Steer", deliveryMode: .steer)
            Issue.record("Expected read-only failure on sendMidTurnSteer")
        } catch let err as LooperAPIError {
            if case .deviceReadOnly = err {
                // expected
            } else {
                Issue.record("Expected .deviceReadOnly, got \(err)")
            }
        }
    }

    // MARK: - 5. Quick Steer vs Queue Wire Payload & Server Receipt Semantics

    @MainActor
    @Test("sendMidTurnSteer sends kind=instruct with interrupt=false for both steer and queue and maps server delivery receipts")
    func sendMidTurnSteerWirePayloadAndReceiptTests() async throws {
        let (profile, tokenStore) = try makeProfileAndStore(scope: .full)
        let profileStore = InMemoryProfileStore(profiles: [profile])

        final class CaptureBox: @unchecked Sendable {
            var bodies: [[String: Any]] = []
        }
        let capture = CaptureBox()

        let session = StubURLSession { request in
            let url = request.url!
            #expect(url.path == "/api/v1/live_workers/send")
            let rawBody = request.httpBody ?? Data()
            let json = (try JSONSerialization.jsonObject(with: rawBody) as? [String: Any]) ?? [:]
            capture.bodies.append(json)

            let delivery = json["delivery"] as? String
            let wireMode = delivery == "queue" ? "queued_after_turn" : "steered"
            let responseJSON = #"""
            {
              "task_id": "t-steer",
              "to": "disp-7",
              "matched_dispatches": ["disp-7"],
              "delivery_mode": "\#(wireMode)",
              "interrupt_status": "\#(wireMode)",
              "message_id": 204
            }
            """#
            return (Data(responseJSON.utf8), makeHTTPResponse(url: url, statusCode: 200))
        }

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 0,
            clientFactory: { p, ts in LooperAPIClient(profile: p, tokenStore: ts, session: session) }
        )

        let steerReceipt = try await store.sendMidTurnSteer(
            taskId: "t-steer",
            dispatchId: "disp-7",
            message: "Adjust error handling",
            deliveryMode: .steer
        )
        #expect(steerReceipt.deliveryMode == .steer)
        #expect(steerReceipt.interruptStatus == "steered")
        #expect(steerReceipt.messageId == 204)

        let queueReceipt = try await store.sendMidTurnSteer(
            taskId: "t-steer",
            dispatchId: "disp-7",
            message: "Run lint after current turn",
            deliveryMode: .queued
        )
        #expect(queueReceipt.deliveryMode == .queued)
        #expect(queueReceipt.interruptStatus == "queued_after_turn")

        #expect(capture.bodies.count == 2)

        // Steer payload: valid kind enum ("instruct"), delivery="steer", interrupt=false (never preempts turn)
        let steerPayload = capture.bodies[0]
        #expect(steerPayload["task_id"] as? String == "t-steer")
        #expect(steerPayload["to"] as? String == "disp-7")
        #expect(steerPayload["body"] as? String == "Adjust error handling")
        #expect(steerPayload["kind"] as? String == "instruct")
        #expect(steerPayload["delivery"] as? String == "steer")
        #expect(steerPayload["interrupt"] as? Bool == false)

        // Queue payload: valid kind enum ("instruct"), delivery="queue", interrupt=false
        let queuePayload = capture.bodies[1]
        #expect(queuePayload["task_id"] as? String == "t-steer")
        #expect(queuePayload["to"] as? String == "disp-7")
        #expect(queuePayload["body"] as? String == "Run lint after current turn")
        #expect(queuePayload["kind"] as? String == "instruct")
        #expect(queuePayload["delivery"] as? String == "queue")
        #expect(queuePayload["interrupt"] as? Bool == false)

        // Verify all server wire delivery_mode variants map cleanly
        #expect(MidTurnSteerDeliveryMode(fromWire: "steered") == .steer)
        #expect(MidTurnSteerDeliveryMode(fromWire: "soft_preempted") == .steer)
        #expect(MidTurnSteerDeliveryMode(fromWire: "dispatched_idle") == .steer)
        #expect(MidTurnSteerDeliveryMode(fromWire: "resumed") == .steer)
        #expect(MidTurnSteerDeliveryMode(fromWire: "queued_after_turn") == .queued)
        #expect(MidTurnSteerDeliveryMode(fromWire: "queue") == .queued)
    }

    // MARK: - 6. Needs You Option Shapes & Standalone Work Item Cards

    @Test("TaskBoardNeedsYouAction decodes server asks[], nested question.options, top-level options, and user_gate fallback")
    func needsYouActionDecodingVariantsTests() throws {
        // 1. Server dashboard projection shape: options nested inside asks[0]
        let serverAsksJSON = #"""
        {
          "item_id": "wi-asks-1",
          "source": "work_item",
          "question": "Choose deployment mode?",
          "asks": [
            {
              "id": "ask-deploy",
              "question": "Choose deployment mode?",
              "options": [
                {"key": "canary", "label": "Canary 10%", "description": "Gradual rollout"},
                {"key": "full", "label": "Full rollout"}
              ],
              "recommended_index": 1,
              "multi_select": true,
              "allow_free_text": false
            }
          ],
          "recommended_index": 1
        }
        """#
        let fromAsks = try JSONDecoder().decode(TaskBoardNeedsYouAction.self, from: Data(serverAsksJSON.utf8))
        #expect(fromAsks.itemId == "wi-asks-1")
        #expect(fromAsks.source == "work_item")
        #expect(fromAsks.askId == "ask-deploy")
        #expect(fromAsks.question == "Choose deployment mode?")
        #expect(fromAsks.options.count == 2)
        #expect(fromAsks.options[0].key == "canary")
        #expect(fromAsks.options[1].key == "full")
        #expect(fromAsks.options[1].isRecommended == true)
        #expect(fromAsks.recommendedOption?.key == "full")
        #expect(fromAsks.multiSelect == true)
        #expect(fromAsks.allowFreeText == false)
        #expect(fromAsks.canSubmitOneTap == true)

        // 2. Nested question object shape with string options
        let nestedQuestionJSON = #"""
        {
          "item_id": "wi-nested-2",
          "question": {
            "id": "ask-nested",
            "text": "Proceed with migration?",
            "options": ["Proceed", "Defer"],
            "recommended_index": 0
          },
          "version": 4
        }
        """#
        let fromNested = try JSONDecoder().decode(TaskBoardNeedsYouAction.self, from: Data(nestedQuestionJSON.utf8))
        #expect(fromNested.itemId == "wi-nested-2")
        #expect(fromNested.askId == "ask-nested")
        #expect(fromNested.question == "Proceed with migration?")
        #expect(fromNested.options.map(\.label) == ["Proceed", "Defer"])
        #expect(fromNested.options[0].isRecommended == true)
        #expect(fromNested.expectedVersion == 4)
        #expect(fromNested.canSubmitOneTap == true)

        // 3. Top-level options shape
        let topLevelJSON = #"""
        {
          "item_id": "wi-top-3",
          "ask_id": "ask-top",
          "question": "Approve PR?",
          "options": [
            {"key": "approve", "label": "Approve", "is_recommended": true},
            {"key": "changes", "label": "Request Changes"}
          ],
          "expected_version": 2
        }
        """#
        let fromTop = try JSONDecoder().decode(TaskBoardNeedsYouAction.self, from: Data(topLevelJSON.utf8))
        #expect(fromTop.askId == "ask-top")
        #expect(fromTop.options.count == 2)
        #expect(fromTop.recommendedOption?.key == "approve")
        #expect(fromTop.expectedVersion == 2)
        #expect(fromTop.canSubmitOneTap == true)

        // 4. user_gate shape with null item_id and empty asks -> safe read-only fallback
        let userGateJSON = #"""
        {
          "item_id": null,
          "source": "user_gate",
          "question": "Waiting for your reply on plan",
          "asks": [],
          "recommended_index": null
        }
        """#
        let fromGate = try JSONDecoder().decode(TaskBoardNeedsYouAction.self, from: Data(userGateJSON.utf8))
        #expect(fromGate.itemId.isEmpty)
        #expect(fromGate.source == "user_gate")
        #expect(fromGate.question == "Waiting for your reply on plan")
        #expect(fromGate.options.isEmpty)
        #expect(fromGate.canSubmitOneTap == false)
    }

    @Test("TaskBoardItem decodes standalone Work Item card with null task_id safely")
    func standaloneWorkItemBoardCardDecodingTest() throws {
        let standaloneJSON = #"""
        {
          "card_id": "work_item:wi-standalone-9",
          "task_id": null,
          "work_item_id": "wi-standalone-9",
          "title": "Design API contract",
          "summary": "Waiting for owner sign-off",
          "board_column": "needs_you",
          "task_status": null,
          "work_item_status": "needs_you",
          "bot_id": "manager",
          "bot_tag": "Secretary",
          "needs_you": {
            "item_id": "wi-standalone-9",
            "source": "work_item",
            "question": "Approve contract?",
            "asks": [
              {
                "id": "ask-contract",
                "question": "Approve contract?",
                "options": [
                  {"key": "yes", "label": "Yes"},
                  {"key": "no", "label": "No"}
                ],
                "recommended_index": 0
              }
            ]
          }
        }
        """#

        let card = try JSONDecoder().decode(TaskBoardItem.self, from: Data(standaloneJSON.utf8))
        #expect(card.id == "work_item:wi-standalone-9")
        #expect(card.taskId.isEmpty)
        #expect(card.hasTask == false)
        #expect(card.isStandaloneWorkItem == true)
        #expect(card.workItemId == "wi-standalone-9")
        #expect(card.status == "needs_you")
        #expect(card.column == .needsYou)
        #expect(card.latestProgress == "Waiting for owner sign-off")
        #expect(card.needsYou?.askId == "ask-contract")
        #expect(card.needsYou?.options.count == 2)
        #expect(card.needsYou?.canSubmitOneTap == true)
    }
}
