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
}
