import Foundation
import Testing
@testable import LooperKit

@Suite("Fleet Pulse, Recursive Session->Worker Tree & Session Route Correction")
struct FleetPulseAndSessionRoutingTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-fp-01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_fleetpulse"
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

    // MARK: - 1. FleetPulseSnapshot Decoding & Worker Projection

    @Test("FleetPulseSnapshot decodes full payload with nullable fields and projects LiveWorkerSummary")
    func decodesFleetPulseSnapshotAndProjectsWorkerSummary() throws {
        let json = #"""
        {
          "server_time": "2026-12-22T09:00:00Z",
          "summary": {
            "working_sessions": 2,
            "active_workers": 3,
            "needs_you_sessions": 1,
            "waiting_gates": 2
          },
          "active_sessions": [
            {
              "bot_id": "ios-lead",
              "bot_name": "iOS Lead",
              "session_key": "workspace:web:ws-101",
              "chat_session_id": "ws-101",
              "kind": "workspace",
              "title": "Ship Fleet Pulse UI",
              "project_id": "proj-ios",
              "project_name": "Looper Mobile",
              "runtime_state": "working",
              "status": "working",
              "legacy_task_id": "task-101",
              "task_status": "running",
              "primary_work_dir": "/workspace/mobile",
              "worktree_path": null,
              "waiting_gates": 0,
              "active_worker_count": 2,
              "total_worker_count": 2,
              "last_active_at": "2026-12-22T08:59:50Z"
            },
            {
              "bot_id": "manager",
              "bot_name": "秘书",
              "session_key": "operator:web:op-202",
              "chat_session_id": "",
              "kind": "operator",
              "title": "Morning Triage",
              "project_id": null,
              "project_name": null,
              "runtime_state": "needs_you",
              "status": "needs_you",
              "waiting_gates": 1,
              "active_worker_count": 0,
              "total_worker_count": 0
            }
          ],
          "active_workers": [
            {
              "dispatch_id": "disp-root",
              "task_id": "task-101",
              "manager_id": "ios-lead",
              "bot_name": "iOS Lead",
              "coordinator_session_key": "workspace:web:ws-101",
              "chat_session_id": "worker-disp-root",
              "seat_key": "swift-ui@w1",
              "role_kind": "work",
              "role_key": "ios",
              "title": "SwiftUI Engineer",
              "state": "working",
              "work_dir": "/workspace/wt-1",
              "worktree_mode": "worktree",
              "project_id": "proj-ios",
              "parent_dispatch_id": null,
              "tree_depth": 1,
              "current_activity": "Running swift test",
              "current_activity_kind": "tool",
              "current_activity_started_at": "2026-12-22T08:59:55Z",
              "updated_at": "2026-12-22T08:59:58Z"
            },
            {
              "dispatch_id": "disp-child",
              "task_id": null,
              "manager_id": "ios-lead",
              "bot_name": "iOS Lead",
              "coordinator_session_key": "workspace:web:ws-101",
              "chat_session_id": "worker-disp-child",
              "seat_key": "@reviewer-r1",
              "role_kind": "review",
              "role_key": "reviewer",
              "title": "Concurrency Reviewer",
              "state": "idle",
              "work_dir": "/workspace/wt-1",
              "worktree_mode": "shared",
              "project_id": "proj-ios",
              "parent_dispatch_id": "disp-root",
              "tree_depth": 2,
              "current_activity": null,
              "current_activity_kind": null,
              "current_activity_started_at": null,
              "updated_at": "2026-12-22T08:59:59Z"
            }
          ]
        }
        """#

        let decoded = try JSONDecoder().decode(FleetPulseSnapshot.self, from: Data(json.utf8))
        #expect(decoded.serverTime == "2026-12-22T09:00:00Z")
        #expect(decoded.summary == FleetPulseSummary(workingSessions: 2, activeWorkers: 3, needsYouSessions: 1, waitingGates: 2))
        #expect(decoded.activeSessions.count == 2)
        #expect(decoded.activeSessions[0].effectiveChatSessionId == "ws-101")
        #expect(decoded.activeSessions[0].isWorking == true)
        #expect(decoded.activeSessions[1].effectiveChatSessionId == "op-202")
        #expect(decoded.activeSessions[1].needsYou == true)

        #expect(decoded.activeWorkers.count == 2)
        #expect(decoded.activeWorkers[0].displaySeatName == "@swift-ui@w1")
        #expect(decoded.activeWorkers[0].currentActivity == "Running swift test")
        #expect(decoded.activeWorkers[0].currentActivityKind == "tool")
        #expect(decoded.activeWorkers[1].displaySeatName == "@reviewer-r1")
        #expect(decoded.activeWorkers[1].isReviewer == true)

        let projected = decoded.activeWorkers[0].toLiveWorkerSummary()
        #expect(projected.dispatchId == "disp-root")
        #expect(projected.taskId == "task-101")
        #expect(projected.seatKey == "swift-ui@w1")
        #expect(projected.lastSummary == "Running swift test")
    }

    // MARK: - 2. Recursive Bot Session -> Worker Tree Grouping

    @Test("sessionTrees builds recursive parent->child Worker trees, guards cycles, handles orphans and filters")
    func recursiveSessionWorkerTreeGrouping() throws {
        let sessA = FleetPulseSessionItem(
            botId: "ios-lead",
            botName: "iOS Lead",
            sessionKey: "workspace:web:ws-a",
            chatSessionId: "ws-a",
            title: "iOS Feature",
            projectId: "proj-ios",
            projectName: "Looper iOS",
            runtimeState: "working",
            legacyTaskId: "task-a",
            activeWorkerCount: 3
        )
        let sessB = FleetPulseSessionItem(
            botId: "backend-lead",
            botName: "Backend Lead",
            sessionKey: "workspace:web:ws-b",
            chatSessionId: "ws-b",
            title: "Gate Approval",
            projectId: "proj-core",
            projectName: "Looper Core",
            runtimeState: "needs_you",
            waitingGates: 1
        )

        let w1 = FleetPulseWorkerItem(
            dispatchId: "d-1",
            taskId: "task-a",
            managerId: "ios-lead",
            botName: "iOS Lead",
            coordinatorSessionKey: "workspace:web:ws-a",
            seatKey: "lead@w1",
            state: "working",
            projectId: "proj-ios",
            parentDispatchId: nil,
            treeDepth: 1
        )
        let w2 = FleetPulseWorkerItem(
            dispatchId: "d-2",
            taskId: "task-a",
            managerId: "ios-lead",
            botName: "iOS Lead",
            coordinatorSessionKey: "workspace:web:ws-a",
            seatKey: "sub@w2",
            state: "working",
            projectId: "proj-ios",
            parentDispatchId: "d-1",
            treeDepth: 2
        )
        let w3 = FleetPulseWorkerItem(
            dispatchId: "d-3",
            taskId: "task-a",
            managerId: "ios-lead",
            botName: "iOS Lead",
            coordinatorSessionKey: "workspace:web:ws-a",
            seatKey: "leaf@w3",
            roleKind: "review",
            state: "idle",
            projectId: "proj-ios",
            parentDispatchId: "d-2",
            treeDepth: 3
        )
        let orphan = FleetPulseWorkerItem(
            dispatchId: "d-orphan",
            taskId: nil,
            managerId: "qa-bot",
            botName: "QA Bot",
            coordinatorSessionKey: nil,
            seatKey: "smoke@w9",
            state: "working",
            projectId: "proj-qa",
            parentDispatchId: nil,
            treeDepth: 1
        )

        let snap = FleetPulseSnapshot(
            serverTime: "2026-12-22T09:05:00Z",
            summary: FleetPulseSummary(workingSessions: 1, activeWorkers: 4, needsYouSessions: 1, waitingGates: 1),
            activeSessions: [sessA, sessB],
            activeWorkers: [w1, w2, w3, orphan]
        )

        let allTrees = snap.sessionTrees()
        #expect(allTrees.count == 3)
        // Needs-you session sorts first, then working sessions with nested workers.
        #expect(allTrees[0].session.botId == "backend-lead")
        #expect(allTrees[1].session.botId == "ios-lead")
        #expect(allTrees[1].workerRoots.count == 1)
        #expect(allTrees[1].totalNestedWorkers == 3)

        let flattened = allTrees[1].flattenedWorkers
        #expect(flattened.map(\.worker.dispatchId) == ["d-1", "d-2", "d-3"])
        #expect(flattened.map(\.depth) == [1, 2, 3])

        // Orphan worker gets a synthetic session bucket so it is never dropped.
        #expect(allTrees[2].session.botId == "qa-bot")
        #expect(allTrees[2].flattenedWorkers.map(\.worker.dispatchId) == ["d-orphan"])

        // Filter by botId
        let iosOnly = snap.sessionTrees(botIdFilter: "ios-lead")
        #expect(iosOnly.count == 1)
        #expect(iosOnly[0].session.sessionKey == "workspace:web:ws-a")

        // Filter by projectId
        let coreOnly = snap.sessionTrees(projectIdFilter: "proj-core")
        #expect(coreOnly.count == 1)
        #expect(coreOnly[0].session.botId == "backend-lead")

        // Cycle safety: cyclic parent_dispatch_id must not infinite-loop or drop nodes.
        let cycA = FleetPulseWorkerItem(dispatchId: "cyc-a", seatKey: "a", parentDispatchId: "cyc-b")
        let cycB = FleetPulseWorkerItem(dispatchId: "cyc-b", seatKey: "b", parentDispatchId: "cyc-a")
        let cyclicForest = FleetPulseSnapshot.buildWorkerForest(from: [cycA, cycB])
        let cyclicIds = cyclicForest.flatMap { $0.flattened().map(\.worker.dispatchId) }
        #expect(Set(cyclicIds) == Set(["cyc-a", "cyc-b"]))
    }

    // MARK: - 3. LooperAPIClient Contracts (`/api/v1/fleet/pulse`, `/sessions/list`, `/session_routing/*`)

    @Test("LooperAPIClient calls fleet/pulse, sessions/list, and session_routing/{events_list,reassign_bot,reroute} with exact closed schemas")
    func apiClientFleetPulseAndSessionRoutingContracts() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. POST /api/v1/fleet/pulse
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/fleet/pulse")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["limit"] as? Int == 25)
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["project_id"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "server_time": "2026-12-22T09:10:00Z",
                        "summary": {"working_sessions": 1, "active_workers": 1, "needs_you_sessions": 0, "waiting_gates": 0},
                        "active_sessions": [],
                        "active_workers": []
                      }
                    }
                    """#
                )
            },
            // 2. POST /api/v1/sessions/list
            { request in
                #expect(request.url?.path == "/api/v1/sessions/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["lifecycle_state"] as? String == "active")
                #expect(body?["limit"] as? Int == 50)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "items": [
                          {
                            "bot_id": "ios-lead",
                            "bot_name": "iOS Lead",
                            "session_key": "operator:web:op-123",
                            "chat_session_id": "op-123",
                            "kind": "operator",
                            "title": "Swift 6 Audit",
                            "project_id": "proj-ios",
                            "project_name": "Looper iOS",
                            "lifecycle_state": "active",
                            "runtime_state": "working",
                            "status": "working",
                            "waiting_gates": 0,
                            "active_worker_count": 2,
                            "total_worker_count": 2
                          }
                        ],
                        "next_cursor": null
                      }
                    }
                    """#
                )
            },
            // 3. POST /api/v1/session_routing/events_list
            { request in
                #expect(request.url?.path == "/api/v1/session_routing/events_list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["bot_id"] as? String == "ios-lead")
                #expect(body?["session_key"] as? String == "operator:web:op-123")
                #expect(body?["limit"] as? Int == 10)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "events": [
                          {
                            "id": "rev-1",
                            "source_bot_id": "manager",
                            "source_session_key": "main",
                            "from_bot_id": "manager",
                            "to_bot_id": "ios-lead",
                            "target_session_key": "operator:web:op-123",
                            "target_mode": "existing_session",
                            "route_kind": "auto_route",
                            "hop_depth": 1,
                            "subject": "Fix Xcode build",
                            "state": "routed"
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 4. POST /api/v1/session_routing/reassign_bot
            { request in
                #expect(request.url?.path == "/api/v1/session_routing/reassign_bot")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["from_bot_id"] as? String == "ios-lead")
                #expect(body?["session_key"] as? String == "operator:web:op-123")
                #expect(body?["to_bot_id"] as? String == "backend-lead")
                #expect(body?["handoff_summary"] as? String == "Needs API fix")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "session": {
                          "bot_id": "backend-lead",
                          "bot_name": "Backend Lead",
                          "session_key": "operator:web:op-123",
                          "chat_session_id": "op-123",
                          "kind": "operator",
                          "title": "Swift 6 Audit",
                          "runtime_state": "idle",
                          "status": "idle",
                          "waiting_gates": 0,
                          "active_worker_count": 0,
                          "total_worker_count": 0
                        },
                        "route_event": {
                          "id": "rev-2",
                          "source_bot_id": "ios-lead",
                          "source_session_key": "operator:web:op-123",
                          "from_bot_id": "ios-lead",
                          "to_bot_id": "backend-lead",
                          "target_session_key": "operator:web:op-123",
                          "target_mode": "existing_session",
                          "route_kind": "reassigned",
                          "hop_depth": 0,
                          "state": "routed"
                        },
                        "chat_session_id": "op-123",
                        "handoff_brief": "Transferred session history",
                        "learning_tag": "routing_correction:ios-lead->backend-lead"
                      }
                    }
                    """#
                )
            },
            // 5. POST /api/v1/session_routing/reroute
            { request in
                #expect(request.url?.path == "/api/v1/session_routing/reroute")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["event_id"] as? String == "rev-1")
                #expect(body?["to_bot_id"] as? String == "qa-bot")
                #expect(body?["target_session_key"] == nil)
                #expect(body?["handoff_summary"] as? String == "Send to QA")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "original_event": {
                          "id": "rev-1",
                          "source_bot_id": "manager",
                          "source_session_key": "main",
                          "from_bot_id": "manager",
                          "to_bot_id": "ios-lead",
                          "target_session_key": "operator:web:op-123",
                          "target_mode": "existing_session",
                          "route_kind": "auto_route",
                          "hop_depth": 1,
                          "state": "rerouted",
                          "rerouted_to_event_id": "rev-3"
                        },
                        "new_event": {
                          "id": "rev-3",
                          "source_bot_id": "manager",
                          "source_session_key": "main",
                          "from_bot_id": "ios-lead",
                          "to_bot_id": "qa-bot",
                          "target_session_key": "workspace:web:ws-qa",
                          "target_mode": "new_session",
                          "route_kind": "manual_reroute",
                          "hop_depth": 0,
                          "state": "routed"
                        },
                        "target_session": {
                          "bot_id": "qa-bot",
                          "bot_name": "QA Bot",
                          "session_key": "workspace:web:ws-qa",
                          "chat_session_id": "ws-qa",
                          "kind": "workspace",
                          "title": "Fix Xcode build",
                          "runtime_state": "working",
                          "status": "working",
                          "waiting_gates": 0,
                          "active_worker_count": 0,
                          "total_worker_count": 0
                        },
                        "stopped_previous": true,
                        "learning_tag": "routing_correction:ios-lead->qa-bot"
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let pulse = try await client.fetchFleetPulse(limit: 25, botId: "ios-lead", projectId: "  ")
        #expect(pulse.summary.workingSessions == 1)

        let sessions = try await client.listBotSessions(botId: "ios-lead", projectId: nil, lifecycleState: "active", limit: 50)
        #expect(sessions.items.count == 1)
        #expect(sessions.items[0].projectName == "Looper iOS")
        #expect(sessions.items[0].activeWorkerCount == 2)

        let events = try await client.listSessionRouteEvents(botId: "ios-lead", sessionKey: "operator:web:op-123", state: nil, limit: 10)
        #expect(events.count == 1)
        #expect(events[0].isReroutable == true)

        let reassigned = try await client.reassignSessionBot(
            SessionReassignBotRequest(
                fromBotId: "ios-lead",
                sessionKey: "operator:web:op-123",
                toBotId: "backend-lead",
                handoffSummary: "Needs API fix"
            )
        )
        #expect(reassigned.chatSessionId == "op-123")
        #expect(reassigned.routeEvent.toBotId == "backend-lead")
        #expect(reassigned.learningTag == "routing_correction:ios-lead->backend-lead")

        let rerouted = try await client.rerouteSessionEvent(
            SessionRerouteRequest(
                eventId: "rev-1",
                toBotId: "qa-bot",
                handoffSummary: "Send to QA"
            )
        )
        #expect(rerouted.stoppedPrevious == true)
        #expect(rerouted.originalEvent.state == "rerouted")
        #expect(rerouted.newEvent.toBotId == "qa-bot")
        #expect(rerouted.targetSession?.effectiveChatSessionId == "ws-qa")
    }

    // MARK: - 4. LooperStore Live Fleet Pulse + SSE In-Place Updates & Read-Only Guards

    @Test("LooperStore refreshes Fleet Pulse, patches live_worker.delta/state in place via SSE, and refreshes on session.changed")
    @MainActor
    func storeLiveFleetPulseAndSSEUpdates() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)

        let initialPulse = FleetPulseSnapshot(
            serverTime: "2026-12-22T09:15:00Z",
            summary: FleetPulseSummary(workingSessions: 1, activeWorkers: 1, needsYouSessions: 0, waitingGates: 0),
            activeSessions: [
                FleetPulseSessionItem(
                    botId: "ios-lead",
                    botName: "iOS Lead",
                    sessionKey: "workspace:web:ws-1",
                    chatSessionId: "ws-1",
                    title: "Fleet Pulse",
                    projectId: "proj-ios",
                    projectName: "Looper iOS",
                    runtimeState: "working",
                    activeWorkerCount: 1,
                    totalWorkerCount: 1
                ),
            ],
            activeWorkers: [
                FleetPulseWorkerItem(
                    dispatchId: "d-10",
                    taskId: "t-10",
                    managerId: "ios-lead",
                    botName: "iOS Lead",
                    coordinatorSessionKey: "workspace:web:ws-1",
                    seatKey: "ios@w1",
                    state: "working",
                    projectId: "proj-ios",
                    currentActivity: "Reading files",
                    currentActivityKind: "tool"
                ),
            ]
        )

        let stub = FleetPulseStubClient(initialPulse: initialPulse)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            activityDebounceNanoseconds: 5_000_000,
            clientFactory: { _, _ in stub }
        )

        await store.refreshFleetPulse()
        #expect(store.fleetPulseSupported == true)
        #expect(store.fleetPulse?.activeWorkers.first?.currentActivity == "Reading files")
        let pulseCallsAfterInitial = stub.fleetPulseCallCount
        #expect(pulseCallsAfterInitial == 1)

        // 1. live_worker.delta wrapped in outer /api/mobile/events `event: activity` patches in place with ZERO HTTP calls.
        var parser = SSEParser()
        let deltaFrames = parser.feed(
            """
            id: ep1:10
            event: activity
            data: {"task_id":"t-10","type":"live_worker.delta","dispatch_id":"d-10","seat_key":"ios@w1","kind":"tool_start","text":"xcodebuild","meta":{"tool_use_id":"tu-1","name":"Bash","label":"Running xcodebuild"},"ts":"2026-12-22T09:15:05Z"}


            """
        )
        #expect(deltaFrames.count == 1)
        #expect(deltaFrames[0].event == "activity")
        store.handleRealtimeServerEvent(deltaFrames[0])
        #expect(stub.fleetPulseCallCount == pulseCallsAfterInitial)
        #expect(store.fleetPulse?.activeWorkers.first?.currentActivity == "Running xcodebuild")
        #expect(store.fleetPulse?.activeWorkers.first?.currentActivityKind == "tool")

        // 2. live_worker.state wrapped in outer `event: activity` patches state to idle in place with ZERO HTTP calls.
        let stateFrames = parser.feed(
            """
            id: ep1:11
            event: activity
            data: {"task_id":"t-10","type":"live_worker.state","dispatch_id":"d-10","seat_key":"ios@w1","state":"idle","ts":"2026-12-22T09:15:10Z"}


            """
        )
        #expect(stateFrames.count == 1)
        store.handleRealtimeServerEvent(stateFrames[0])
        #expect(stub.fleetPulseCallCount == pulseCallsAfterInitial)
        #expect(store.fleetPulse?.activeWorkers.first?.state == "idle")
        #expect(store.fleetPulse?.activeWorkers.first?.currentActivity == nil)

        // 3. session.changed wrapped in outer `event: activity` triggers one debounced Fleet Pulse refresh.
        let sessionFrames = parser.feed(
            """
            id: ep1:12
            event: activity
            data: {"task_id":"*","type":"session.changed","bot_id":"ios-lead","session_key":"workspace:web:ws-1"}


            """
        )
        #expect(sessionFrames.count == 1)
        store.handleRealtimeServerEvent(sessionFrames[0])
        for _ in 0 ..< 100 {
            if stub.fleetPulseCallCount > pulseCallsAfterInitial {
                break
            }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(stub.fleetPulseCallCount == pulseCallsAfterInitial + 1)
    }

    @Test("LooperStore enforces read_only guard on reassignSessionBot & rerouteSessionEvent and degrades cleanly on 404")
    @MainActor
    func storeReadOnlyGuardsAnd404Degradation() async throws {
        // 1. Read-only device guard blocks both route-correction writes with zero network calls.
        let (roProfile, roTokens) = try makeProfileAndStore(deviceId: "dev-fp-ro", scope: .readOnly)
        let roStub = FleetPulseStubClient(initialPulse: FleetPulseSnapshot())
        let roStore = LooperStore(
            tokenStore: roTokens,
            profileStore: InMemoryServerProfileStore(profiles: [roProfile], activeId: roProfile.id),
            clientFactory: { _, _ in roStub }
        )

        let roReassign = await roStore.reassignSessionBot(
            fromBotId: "ios-lead",
            sessionKey: "operator:web:op-1",
            toBotId: "manager"
        )
        #expect(roReassign == nil)
        #expect(roStub.reassignCallCount == 0)
        #expect(roStore.lastErrorMessage?.contains("read-only") == true)

        let roReroute = await roStore.rerouteSessionEvent(
            eventId: "rev-1",
            toBotId: "manager"
        )
        #expect(roReroute == nil)
        #expect(roStub.rerouteCallCount == 0)

        // 2. Full device executes reassignSessionBot and switches active target when active session moved.
        let (fullProfile, fullTokens) = try makeProfileAndStore(deviceId: "dev-fp-full", scope: .full)
        let fullStub = FleetPulseStubClient(initialPulse: FleetPulseSnapshot())
        let fullStore = LooperStore(
            tokenStore: fullTokens,
            profileStore: InMemoryServerProfileStore(profiles: [fullProfile], activeId: fullProfile.id),
            clientFactory: { _, _ in fullStub }
        )
        fullStore.selectedManagerId = "ios-lead"
        fullStore.chatSessionId = "op-1"

        let reassigned = await fullStore.reassignSessionBot(
            fromBotId: "ios-lead",
            sessionKey: "operator:web:op-1",
            toBotId: "backend-lead",
            handoffSummary: "Move to backend"
        )
        #expect(reassigned != nil)
        #expect(fullStub.reassignCallCount == 1)
        #expect(fullStore.selectedManagerId == "backend-lead")
        #expect(fullStore.chatSessionId == "op-1")

        // 3. 404 on /api/v1/fleet/pulse sets fleetPulseSupported = false without surfacing an error banner.
        fullStub.fleetPulseError = LooperAPIError.apiError(code: "not_found", message: "Not found", statusCode: 404)
        await fullStore.refreshFleetPulse()
        #expect(fullStore.fleetPulseSupported == false)
        #expect(fullStore.fleetPulse == nil)
        #expect(fullStore.lastErrorMessage == nil)
    }

    @Test("LooperStore localizes working/idle status labels and guards read_only session mutations")
    @MainActor
    func storeWorkingIdleLocalizationAndReadOnlySessionMutations() async throws {
        let (roProfile, roTokens) = try makeProfileAndStore(deviceId: "dev-fp-ro-sess", scope: .readOnly)
        let roStub = FleetPulseStubClient(initialPulse: FleetPulseSnapshot())
        let store = LooperStore(
            tokenStore: roTokens,
            profileStore: InMemoryServerProfileStore(profiles: [roProfile], activeId: roProfile.id),
            clientFactory: { _, _ in roStub }
        )

        store.languagePreference = .zh
        #expect(store.localizedStatusLabel("working") == "运行中")
        #expect(store.localizedStatusLabel("idle") == "待命")
        store.languagePreference = .en
        #expect(store.localizedStatusLabel("working") == "Working")
        #expect(store.localizedStatusLabel("idle") == "Idle")

        let created = await store.createSession(name: "Should Not Create")
        #expect(created == nil)
        #expect(roStub.sessionMutationCallCount == 0)
        #expect(store.lastErrorMessage?.contains("read-only") == true)

        store.lastErrorMessage = nil
        await store.renameSession(sessionId: "op-1", name: "Blocked")
        #expect(roStub.sessionMutationCallCount == 0)
        #expect(store.lastErrorMessage?.contains("read-only") == true)

        store.lastErrorMessage = nil
        await store.archiveSession(sessionId: "op-1")
        #expect(roStub.sessionMutationCallCount == 0)
        #expect(store.lastErrorMessage?.contains("read-only") == true)

        store.lastErrorMessage = nil
        await store.restoreSession(sessionId: "op-1")
        #expect(roStub.sessionMutationCallCount == 0)
        #expect(store.lastErrorMessage?.contains("read-only") == true)
    }
}

private final class FleetPulseStubClient: LooperClientProtocol, @unchecked Sendable {
    private let lock = NSLock()
    var initialPulse: FleetPulseSnapshot
    var fleetPulseError: (any Error)?
    private(set) var fleetPulseCallCount = 0
    private(set) var reassignCallCount = 0
    private(set) var rerouteCallCount = 0
    private(set) var sessionMutationCallCount = 0

    init(initialPulse: FleetPulseSnapshot) {
        self.initialPulse = initialPulse
    }

    func exchangePairingCode(baseURL: URL, request: PairExchangeRequest) async throws -> PairExchangeResponse {
        PairExchangeResponse(deviceId: "dev-fp", deviceToken: "looper_dev_fp")
    }
    func fetchBootstrap() async throws -> BootstrapSnapshot {
        BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "fp:1")
    }
    func fetchBootstrap(at baseURL: URL, bearerToken: String) async throws -> BootstrapSnapshot {
        try await fetchBootstrap()
    }
    func resolveReachableEndpoint(for profile: ServerProfile) async throws -> (url: URL, snapshot: BootstrapSnapshot) {
        (profile.baseURL, try await fetchBootstrap())
    }
    func fetchTaskDetail(taskId: String) async throws -> TaskSummary {
        TaskSummary(taskId: taskId, name: taskId, status: "running")
    }
    func fetchChatHistory(sessionId: String, limit: Int) async throws -> ChatHistoryResponse {
        ChatHistoryResponse(messages: [], hasMore: false, nextBefore: nil)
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
        ChatSendResponse(correlationId: "corr-fp")
    }
    func streamManagerReply(correlationId: String) -> AsyncThrowingStream<ManagerReplyEvent, any Error> {
        AsyncThrowingStream { $0.finish() }
    }
    func stopManagerTurn(messageId: String) async throws {}
    func replyGate(taskId: String, gate: String, text: String, agendaItem: String?, option: String?) async throws -> GateReplyResponse {
        GateReplyResponse(taskId: taskId, delivered: "ok")
    }
    func endGate(taskId: String, gate: String, text: String?) async throws -> GateReplyResponse {
        GateReplyResponse(taskId: taskId, delivered: "ok")
    }
    func confirmClientRequest(requestId: String) async throws -> ClientRequestDecisionResponse {
        ClientRequestDecisionResponse(requestId: requestId, state: "applied")
    }
    func declineClientRequest(requestId: String, reason: String?) async throws -> ClientRequestDecisionResponse {
        ClientRequestDecisionResponse(requestId: requestId, state: "declined")
    }
    func registerPushToken(_ registration: PushTokenRegistration) async throws {}
    func disconnect() async throws {}
    func streamServerEvents(lastEventId: String?) -> AsyncThrowingStream<SSEStreamOutput, any Error> {
        AsyncThrowingStream { $0.finish() }
    }

    func createManagerSession(name: String, profileId: String?, managerId: String?) async throws -> ManagerSessionInfo {
        lock.withLock { sessionMutationCallCount += 1 }
        return ManagerSessionInfo(key: "operator:web:op-created", kind: "operator", name: name, sessionId: "op-created")
    }

    func renameManagerSession(sessionId: String, name: String, managerId: String?) async throws -> ManagerSessionInfo {
        lock.withLock { sessionMutationCallCount += 1 }
        return ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: name, sessionId: sessionId)
    }

    func archiveManagerSession(sessionId: String, managerId: String?) async throws -> ManagerSessionInfo {
        lock.withLock { sessionMutationCallCount += 1 }
        return ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: sessionId, sessionId: sessionId, state: "archived")
    }

    func restoreManagerSession(sessionId: String, managerId: String?) async throws -> ManagerSessionInfo {
        lock.withLock { sessionMutationCallCount += 1 }
        return ManagerSessionInfo(key: "operator:web:\(sessionId)", kind: "operator", name: sessionId, sessionId: sessionId, state: "active")
    }

    func fetchFleetPulse(limit: Int?, botId: String?, projectId: String?) async throws -> FleetPulseSnapshot {
        let err = lock.withLock {
            fleetPulseCallCount += 1
            return fleetPulseError
        }
        if let err { throw err }
        return lock.withLock { initialPulse }
    }

    func reassignSessionBot(_ request: SessionReassignBotRequest) async throws -> SessionReassignBotResponse {
        lock.withLock { reassignCallCount += 1 }
        return SessionReassignBotResponse(
            session: FleetPulseSessionItem(
                botId: request.toBotId,
                botName: request.toBotId,
                sessionKey: request.sessionKey,
                chatSessionId: "op-1",
                title: "Session"
            ),
            routeEvent: SessionRouteEvent(
                id: "rev-reassigned",
                fromBotId: request.fromBotId,
                toBotId: request.toBotId,
                targetSessionKey: request.sessionKey,
                routeKind: "reassigned",
                state: "routed"
            ),
            chatSessionId: "op-1",
            handoffBrief: "Reassigned",
            learningTag: "routing_correction:\(request.fromBotId)->\(request.toBotId)"
        )
    }

    func rerouteSessionEvent(_ request: SessionRerouteRequest) async throws -> SessionRerouteResponse {
        lock.withLock { rerouteCallCount += 1 }
        return SessionRerouteResponse(
            originalEvent: SessionRouteEvent(
                id: request.eventId,
                toBotId: "ios-lead",
                targetSessionKey: "operator:web:op-1",
                state: "rerouted"
            ),
            newEvent: SessionRouteEvent(
                id: "rev-new",
                toBotId: request.toBotId,
                targetSessionKey: request.targetSessionKey ?? "workspace:web:ws-new",
                routeKind: "manual_reroute",
                state: "routed"
            ),
            stoppedPrevious: true,
            learningTag: "routing_correction:ios-lead->\(request.toBotId)"
        )
    }
}
