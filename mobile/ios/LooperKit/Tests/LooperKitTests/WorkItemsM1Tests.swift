import Foundation
import Testing
@testable import LooperKit

@Suite("M1 Work Items, Automations & Contract Gates (`/api/v1/work_items/*`, `/api/v1/automations/*`, `/api/v1/contract_gates/*`)")
struct WorkItemsM1Tests {
    private func makeProfileAndStore(
        deviceId: String = "dev-m1-01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_m1workitems"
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

    @Test("WorkItem, AutomationSummary, and ContractGateSummary decode full payloads accurately")
    func decodesFullPayloads() throws {
        let workItemsJSON = #"""
        {
          "items": [
            {
              "item_id": "wi_a1b2c3d4e5f6",
              "title": "PR CI failed after 2 auto-fix attempts",
              "summary": "Tests failed in the iOS suite after two automated retries.",
              "status": "needs_you",
              "priority": "high",
              "manager_id": "ios-lead",
              "project_id": "proj_1",
              "session_key": "operator:web:op-123",
              "worker_dispatch_id": "disp_999",
              "source_kind": "watch_pr",
              "source_ref": "aut_112233",
              "asks": [
                {
                  "id": "q1",
                  "question": "How would you like to proceed with the failing PR?",
                  "options": [
                    {"key": "retry", "label": "Allow 1 more retry", "description": "Give the original worker one extra budget"},
                    {"key": "takeover", "label": "Take over manually", "description": "Pause automation and keep branch"}
                  ],
                  "recommended_index": 0,
                  "multi_select": false,
                  "allow_free_text": true
                }
              ],
              "answers": [
                {
                  "ask_id": "q0",
                  "selected": "retry",
                  "free_text": "check timeouts"
                }
              ],
              "needs_you_since": "2026-12-27T01:00:00Z",
              "wake_source_kind": "watch",
              "wake_source_id": "watch_1",
              "wake_at": "2026-12-30T01:00:00Z",
              "wake_reason": "Wait for CI",
              "wake_fired_at": null,
              "version": 4,
              "created_by": "system",
              "created_at": "2026-12-27T00:30:00Z",
              "updated_at": "2026-12-27T01:00:00Z",
              "closed_at": null
            }
          ],
          "total": 1,
          "next_cursor": null
        }
        """#

        let list = try JSONDecoder().decode(WorkItemsListResult.self, from: Data(workItemsJSON.utf8))
        #expect(list.supported == true)
        #expect(list.total == 1)
        #expect(list.items.count == 1)
        let item = list.items[0]
        #expect(item.itemId == "wi_a1b2c3d4e5f6")
        #expect(item.parsedStatus == .needsYou)
        #expect(item.parsedPriority == .high)
        #expect(item.version == 4)
        #expect(item.asks.count == 1)
        #expect(item.asks[0].recommendedOption?.key == "retry")
        #expect(item.asks[0].options.count == 2)
        #expect(item.answers.count == 1)
        #expect(item.answers[0].selected == ["retry"])
        #expect(item.answers[0].freeText == "check timeouts")

        let automationsJSON = #"""
        {
          "automations": [
            {
              "automation_id": "aut_112233445566",
              "name": "Watch iOS PR #2700",
              "kind": "watch_pr",
              "enabled": true,
              "manager_id": "ios-lead",
              "project_id": "proj_1",
              "cron": null,
              "timezone": "UTC",
              "event_source": "entity_watch",
              "precheck_command": "git status --short",
              "once": false,
              "deadline_at": null,
              "entity_ref": "foolzzz/looper#2700",
              "max_fix_attempts": 2,
              "fix_attempts_used": 1,
              "owner_gate": true,
              "next_fire_at": null,
              "last_fired_at": "2026-12-27T01:10:00Z",
              "created_at": "2026-12-27T00:00:00Z",
              "updated_at": "2026-12-27T01:10:00Z"
            }
          ]
        }
        """#
        let autList = try JSONDecoder().decode(AutomationsListResult.self, from: Data(automationsJSON.utf8))
        #expect(autList.supported == true)
        #expect(autList.automations.count == 1)
        #expect(autList.automations[0].kind == "watch_pr")
        #expect(autList.automations[0].entityRef == "foolzzz/looper#2700")
        #expect(autList.automations[0].fixAttemptsUsed == 1)
        #expect(autList.automations[0].maxFixAttempts == 2)

        let decisionsJSON = #"""
        {
          "decisions": [
            {
              "decision_id": "dec_998877665544",
              "manager_id": "manager",
              "session_key": "operator:web:op-123",
              "work_item_id": "wi_a1b2c3d4e5f6",
              "action_class": "pr.merge",
              "requested_level": "L2_act_notify",
              "level_applied": "L1_confirm",
              "basis_kind": "none",
              "basis_ref": "",
              "demoted": true,
              "demote_reason": "no_basis_auto_demote",
              "outcome": "escalated_needs_you",
              "payload_summary": {"repo": "foolzzz/looper", "pr": 2700},
              "created_at": "2026-12-27T01:15:00Z"
            }
          ]
        }
        """#
        let decList = try JSONDecoder().decode(ContractGateDecisionsListResult.self, from: Data(decisionsJSON.utf8))
        #expect(decList.supported == true)
        #expect(decList.decisions.count == 1)
        #expect(decList.decisions[0].demoted == true)
        #expect(decList.decisions[0].levelApplied == "L1_confirm")
        #expect(decList.decisions[0].payloadSummary["pr"]?.intValue == 2700)
    }

    @Test("M1 models tolerate missing or null optional fields from older or minimal payloads")
    func toleratesMinimalPayloads() throws {
        let emptyWorkItems = try JSONDecoder().decode(WorkItemsListResult.self, from: Data("{}".utf8))
        #expect(emptyWorkItems.supported == true)
        #expect(emptyWorkItems.items.isEmpty)
        #expect(emptyWorkItems.total == 0)

        let minimalItem = try JSONDecoder().decode(
            WorkItem.self,
            from: Data(#"{"item_id":"wi_min","title":"Minimal","asks":null,"answers":null}"#.utf8)
        )
        #expect(minimalItem.itemId == "wi_min")
        #expect(minimalItem.parsedStatus == .planned)
        #expect(minimalItem.parsedPriority == .normal)
        #expect(minimalItem.asks.isEmpty)
        #expect(minimalItem.answers.isEmpty)
        #expect(minimalItem.version == 1)

        let emptyAutomations = try JSONDecoder().decode(AutomationsListResult.self, from: Data("{}".utf8))
        #expect(emptyAutomations.supported == true)
        #expect(emptyAutomations.automations.isEmpty)

        let emptyDecisions = try JSONDecoder().decode(ContractGateDecisionsListResult.self, from: Data("{}".utf8))
        #expect(emptyDecisions.supported == true)
        #expect(emptyDecisions.decisions.isEmpty)
    }

    // MARK: - 2. API Client Endpoints, Conflict Handling & 403/404 Graceful Degradation

    @Test("LooperAPIClient calls all M1 endpoints with exact paths and closed schemas")
    func apiClientAllM1Endpoints() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let recorded = M1RecordedRequests()

        let session = M1MockURLSession { request in
            let bodyObj = request.httpBody.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
            let path = request.url?.path ?? ""
            recorded.append(path: path, body: bodyObj)

            switch path {
            case "/api/v1/work_items/list":
                return Self.okEnvelope(#"""
                {"items":[{"item_id":"wi_01","title":"Review PR","status":"needs_you","version":2,"asks":[{"id":"q1","question":"Merge?","options":[{"key":"yes","label":"Yes"}]}]}],"total":1,"next_cursor":null}
                """#, url: request.url!)
            case "/api/v1/work_items/get":
                return Self.okEnvelope(#"""
                {"item":{"item_id":"wi_01","title":"Review PR","status":"needs_you","version":2},"events":[{"event_id":10,"item_id":"wi_01","event_type":"asked","actor_kind":"agent","actor_id":"manager","via":"system"}],"links":[{"link_id":3,"item_id":"wi_01","target_kind":"pr","target_ref":"foolzzz/looper#2700","relation":"owns"}]}
                """#, url: request.url!)
            case "/api/v1/work_items/answer":
                return Self.okEnvelope(#"""
                {"item":{"item_id":"wi_01","title":"Review PR","status":"in_progress","version":3},"event":{"event_id":11,"item_id":"wi_01","event_type":"answered","via":"ios"},"woke":true}
                """#, url: request.url!)
            case "/api/v1/work_items/done":
                return Self.okEnvelope(#"""
                {"item":{"item_id":"wi_01","title":"Review PR","status":"done","version":4},"event":{"event_id":12,"item_id":"wi_01","event_type":"status_changed","from_status":"in_progress","to_status":"done"}}
                """#, url: request.url!)
            case "/api/v1/work_items/cancel":
                return Self.okEnvelope(#"""
                {"item":{"item_id":"wi_02","title":"Cancel me","status":"cancelled","version":2},"event":{"event_id":13,"item_id":"wi_02","event_type":"status_changed","to_status":"cancelled"}}
                """#, url: request.url!)
            case "/api/v1/automations/list":
                return Self.okEnvelope(#"""
                {"automations":[{"automation_id":"aut_1","name":"Watch PR","kind":"watch_pr","enabled":true}]}
                """#, url: request.url!)
            case "/api/v1/contract_gates/decisions_list":
                return Self.okEnvelope(#"""
                {"decisions":[{"decision_id":"dec_1","action_class":"pr.merge","requested_level":"L2_act_notify","level_applied":"L1_confirm","basis_kind":"none","demoted":true,"outcome":"escalated_needs_you"}]}
                """#, url: request.url!)
            default:
                Issue.record("Unexpected path: \(path)")
                return Self.httpResponse(statusCode: 404, body: "{}", url: request.url!)
            }
        }

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: session)

        let listed = try await client.listWorkItems(needsYouOnly: true, limit: 25)
        #expect(listed.supported == true)
        #expect(listed.items.count == 1)
        #expect(listed.items[0].itemId == "wi_01")

        let detail = try await client.getWorkItem(itemId: "wi_01", includeEvents: true, includeLinks: true)
        #expect(detail.supported == true)
        #expect(detail.events.count == 1)
        #expect(detail.links.count == 1)

        let answered = try await client.answerWorkItem(
            WorkItemAnswerRequest(
                itemId: "wi_01",
                answers: [WorkItemAnswer(askId: "q1", selected: ["yes"], freeText: "LGTM")],
                expectedVersion: 2,
                via: "ios"
            )
        )
        #expect(answered.woke == true)
        #expect(answered.item.version == 3)
        #expect(answered.item.parsedStatus == .inProgress)

        let doneRes = try await client.doneWorkItem(itemId: "wi_01", expectedVersion: 3, resolution: "Merged")
        #expect(doneRes.item.parsedStatus == .done)

        let cancelRes = try await client.cancelWorkItem(itemId: "wi_02", expectedVersion: 1, reason: "Superseded")
        #expect(cancelRes.item.parsedStatus == .cancelled)

        let automations = try await client.listAutomations(kind: "watch_pr", enabled: true, limit: 50)
        #expect(automations.supported == true)
        #expect(automations.automations.count == 1)

        let decisions = try await client.listContractGateDecisions(demotedOnly: true, limit: 20)
        #expect(decisions.supported == true)
        #expect(decisions.decisions.count == 1)

        let snapshot = recorded.snapshot()
        #expect(snapshot.map(\.path) == [
            "/api/v1/work_items/list",
            "/api/v1/work_items/get",
            "/api/v1/work_items/answer",
            "/api/v1/work_items/done",
            "/api/v1/work_items/cancel",
            "/api/v1/automations/list",
            "/api/v1/contract_gates/decisions_list",
        ])
        #expect(snapshot[2].body["expected_version"] as? Int == 2)
        #expect(snapshot[2].body["via"] as? String == "ios")
    }

    @Test("LooperAPIClient maps 409 conflict to typed WorkItemConflict and degrades 403/404 silently on reads")
    func handles409ConflictAnd403Or404Degradation() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()

        let session = M1MockURLSession { request in
            let path = request.url?.path ?? ""
            switch path {
            case "/api/v1/work_items/list":
                return Self.httpResponse(
                    statusCode: 404,
                    body: #"{"status":"error","error":{"code":"not_found","message":"unknown operation"}}"#,
                    url: request.url!
                )
            case "/api/v1/automations/list":
                return Self.httpResponse(
                    statusCode: 403,
                    body: #"{"status":"error","error":{"code":"forbidden","message":"automations disabled"}}"#,
                    url: request.url!
                )
            case "/api/v1/contract_gates/decisions_list":
                return Self.httpResponse(
                    statusCode: 403,
                    body: #"{"status":"error","error":{"code":"forbidden","message":"operator only"}}"#,
                    url: request.url!
                )
            case "/api/v1/work_items/answer":
                return Self.httpResponse(
                    statusCode: 409,
                    body: #"{"status":"error","error":{"code":"conflict","message":"Work item version mismatch","details":{"reason":"version_mismatch","current_version":7,"state":"in_progress"}}}"#,
                    url: request.url!
                )
            default:
                return Self.httpResponse(statusCode: 404, body: "{}", url: request.url!)
            }
        }

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: session)

        let listRes = try await client.listWorkItems()
        #expect(listRes.supported == false)
        #expect(listRes.items.isEmpty)

        let autRes = try await client.listAutomations()
        #expect(autRes.supported == false)
        #expect(autRes.automations.isEmpty)

        let decRes = try await client.listContractGateDecisions()
        #expect(decRes.supported == false)
        #expect(decRes.decisions.isEmpty)

        do {
            _ = try await client.answerWorkItem(
                WorkItemAnswerRequest(
                    itemId: "wi_conflict",
                    answers: [WorkItemAnswer(askId: "q1", selected: ["yes"])],
                    expectedVersion: 5
                )
            )
            Issue.record("Expected 409 workItemConflict error")
        } catch let error as LooperAPIError {
            let conflict = error.workItemConflict
            #expect(conflict != nil)
            #expect(conflict?.reason == "version_mismatch")
            #expect(conflict?.currentVersion == 7)
            #expect(conflict?.currentStatus == "in_progress")
        }
    }

    // MARK: - 3. SSE Event Decoding

    @Test("ServerRealtimeEvent decodes all 4 M1 SSE event types")
    func decodesM1SSEEvents() {
        let updated = ServerRealtimeEvent.decode(
            from: SSEEvent(
                id: "101",
                event: "work_item.updated",
                data: #"{"item_id":"wi_01","status":"in_progress","version":3,"manager_id":"ios-lead","title":"Ship M1","needs_you_count":0}"#
            )
        )
        #expect(updated == .workItemUpdated(
            WorkItemUpdatedEvent(
                itemId: "wi_01",
                status: "in_progress",
                version: 3,
                managerId: "ios-lead",
                title: "Ship M1",
                needsYouCount: 0
            )
        ))

        let needsYou = ServerRealtimeEvent.decode(
            from: SSEEvent(
                id: "102",
                event: "work_item.needs_you",
                data: #"{"item_id":"wi_02","title":"Approve retry","manager_id":"manager","asks_count":1,"needs_you_since":"2026-12-27T02:00:00Z"}"#
            )
        )
        #expect(needsYou == .workItemNeedsYou(
            WorkItemNeedsYouEvent(
                itemId: "wi_02",
                title: "Approve retry",
                managerId: "manager",
                asksCount: 1,
                needsYouSince: "2026-12-27T02:00:00Z"
            )
        ))

        let autUpdated = ServerRealtimeEvent.decode(
            from: SSEEvent(
                id: "103",
                event: "automation.run_updated",
                data: #"{"automation_id":"aut_1","run_id":"arun_9","status":"circuit_broken","subject_key":"pr:foolzzz/looper#2700","folded_count":2}"#
            )
        )
        #expect(autUpdated == .automationRunUpdated(
            AutomationRunUpdatedEvent(
                automationId: "aut_1",
                runId: "arun_9",
                status: "circuit_broken",
                subjectKey: "pr:foolzzz/looper#2700",
                foldedCount: 2
            )
        ))

        let gateBlocked = ServerRealtimeEvent.decode(
            from: SSEEvent(
                id: "104",
                event: "contract_gate.blocked",
                data: #"{"package_id":"cpkg_1","repo":"foolzzz/looper","gate_decision":"needs_you","gate_reasons":["protected_path_touched"],"work_item_id":"wi_02"}"#
            )
        )
        #expect(gateBlocked == .contractGateBlocked(
            ContractGateBlockedEvent(
                packageId: "cpkg_1",
                repo: "foolzzz/looper",
                gateDecision: "needs_you",
                gateReasons: ["protected_path_touched"],
                workItemId: "wi_02"
            )
        ))
    }

    // MARK: - 4. LooperStore & Push / Deep-Link Routing

    @Test("LooperStore refreshes Work Items on SSE events, handles answer + 409 conflict, and routes push notifications")
    @MainActor
    func storeLifecycleSSEAndPushRouting() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let stub = M1StubClient()

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 5_000_000,
            clientFactory: { _, _ in stub }
        )

        // Initial load
        await store.refreshWorkItems()
        #expect(store.workItemsSupported == true)
        #expect(store.needsYouWorkItems.count == 1)
        #expect(store.inboxBadgeCount == 1)

        // Simulate 409 conflict on first answer attempt
        stub.setNextAnswerConflict(WorkItemConflict(reason: "version_mismatch", currentVersion: 3, currentStatus: "needs_you", message: "Version mismatch"))
        let firstItem = try #require(store.needsYouWorkItems.first)
        let conflictRes = await store.answerWorkItem(
            firstItem,
            answers: [WorkItemAnswer(askId: "q1", selected: ["retry"])]
        )
        if case .failure(let err) = conflictRes {
            #expect(err.workItemConflict?.currentVersion == 3)
        } else {
            Issue.record("Expected conflict failure")
        }

        // Answer succeeds on retry
        stub.setNextAnswerConflict(nil)
        let okRes = await store.answerWorkItem(
            firstItem,
            answers: [WorkItemAnswer(askId: "q1", selected: ["retry"])]
        )
        if case .success(let answered) = okRes {
            #expect(answered.woke == true)
            #expect(answered.item.parsedStatus == .inProgress)
        } else {
            Issue.record("Expected successful answer")
        }
        #expect(store.needsYouWorkItems.isEmpty)

        // SSE work_item.needs_you triggers debounced refresh
        let beforeRefreshCount = stub.listWorkItemsCallCount()
        store.handleRealtimeServerEvent(
            SSEEvent(
                id: "200",
                event: "work_item.needs_you",
                data: #"{"item_id":"wi_new","title":"New ask","manager_id":"manager","asks_count":1}"#
            )
        )
        try await Task.sleep(nanoseconds: 50_000_000)
        #expect(stub.listWorkItemsCallCount() > beforeRefreshCount)

        // Deep link looper://work_item/wi_01 navigates to Inbox and highlights work item
        let handled = store.handleDeepLinkURL(URL(string: "looper://work_item/wi_01")!)
        #expect(handled == true)
        #expect(store.selectedTab == .inbox)
        #expect(store.highlightedWorkItemId == "wi_01")

        // PushNotificationRoute parses work_item_needs_you
        let parsedPush = PushNotificationRoute.parse(userInfo: [
            "looper": [
                "event_kind": "work_item_needs_you",
                "entity_id": "wi_push_99",
                "device_id": profile.deviceId,
            ]
        ])
        #expect(parsedPush?.destination == .workItem(id: "wi_push_99"))
        if let parsedPush {
            await store.handlePushNotification(parsedPush)
            #expect(store.selectedTab == .inbox)
            #expect(store.highlightedWorkItemId == "wi_push_99")
        }
    }

    // MARK: - Helpers

    private static func okEnvelope(_ resultJSON: String, url: URL) -> (Data, URLResponse) {
        httpResponse(statusCode: 200, body: #"{"status":"ok","result":\#(resultJSON)}"#, url: url)
    }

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

private final class M1RecordedRequests: @unchecked Sendable {
    struct Entry {
        let path: String
        let body: [String: Any]
    }
    private let lock = NSLock()
    private var entries: [Entry] = []

    func append(path: String, body: [String: Any]) {
        lock.lock()
        defer { lock.unlock() }
        entries.append(Entry(path: path, body: body))
    }

    func snapshot() -> [Entry] {
        lock.lock()
        defer { lock.unlock() }
        return entries
    }
}

private final class M1MockURLSession: URLSessionProtocol, @unchecked Sendable {
    private let handler: @Sendable (URLRequest) async throws -> (Data, URLResponse)

    init(handler: @escaping @Sendable (URLRequest) async throws -> (Data, URLResponse)) {
        self.handler = handler
    }

    func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        try await handler(request)
    }
}

private final class M1StubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    private var _listWorkItemsCalls = 0
    private var _nextConflict: WorkItemConflict?

    func setNextAnswerConflict(_ conflict: WorkItemConflict?) {
        lock.lock()
        defer { lock.unlock() }
        _nextConflict = conflict
    }

    func listWorkItemsCallCount() -> Int {
        lock.lock()
        defer { lock.unlock() }
        return _listWorkItemsCalls
    }

    func listWorkItems(
        statuses: [String]?,
        managerId: String?,
        projectId: String?,
        needsYouOnly: Bool?,
        limit: Int?,
        cursor: String?
    ) async throws -> WorkItemsListResult {
        lock.withLock {
            _listWorkItemsCalls += 1
        }
        return WorkItemsListResult(
            items: [
                WorkItem(
                    itemId: "wi_01",
                    title: "Needs your call",
                    summary: "Pick an option to proceed",
                    status: "needs_you",
                    priority: "high",
                    asks: [
                        WorkItemAsk(
                            id: "q1",
                            question: "Proceed?",
                            options: [WorkItemAskOption(key: "retry", label: "Retry")],
                            recommendedIndex: 0
                        )
                    ],
                    version: 2
                )
            ],
            total: 1
        )
    }

    func answerWorkItem(_ request: WorkItemAnswerRequest) async throws -> WorkItemAnswerResult {
        let conflict: WorkItemConflict? = lock.withLock { _nextConflict }
        if let conflict {
            throw LooperAPIError.workItemConflict(conflict)
        }
        return WorkItemAnswerResult(
            item: WorkItem(
                itemId: request.itemId,
                title: "Needs your call",
                status: request.nextStatus ?? "in_progress",
                version: (request.expectedVersion ?? 1) + 1
            ),
            woke: true
        )
    }

    private func emptySnapshot() -> BootstrapSnapshot {
        BootstrapSnapshot(
            serverVersion: "2.16.0",
            serverName: "Studio Mac",
            deviceId: "dev-m1-01",
            eventSeq: "1",
            activeTasks: [],
            pendingGates: [],
            pendingClientRequests: []
        )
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
        ServerHealthSummary(status: "ok", version: "2.16.0")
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
