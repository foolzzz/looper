import Foundation
import Testing
@testable import LooperKit

@Suite("Live Workers, Auto-Review, Per-Task Sessions & Enriched Delegation Receipts")
struct LiveWorkersAndReviewTests {
    private func makeProfileAndStore(
        scope: DeviceScope = .full,
        token: String = "looper_dev_liveworkers"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: "dev-lw-01",
            scope: scope
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    // MARK: - 1. Enriched & Legacy Delegation Receipt Parsing

    @Test("DelegationReceiptParser parses both legacy and enriched task-linked delegation lines")
    func parsesLegacyAndEnrichedDelegationReceipts() throws {
        let content = """
        已转交对应负责人跟进。

        ⚡ 已转交 后端专家（backend-lead）跟进：修复超时重试（协作单 #c1）
        ⚡ 已转交 iOS 专家（ios-lead）跟进：适配实时席位面板（协作单 #c2 · 任务 #task-42）
        ⚡ 已转交 QA Bot(qa_bot)跟进: 跑回归测试(协作单 #c3 · 任务 #t_99)
        """

        let extracted = DelegationReceiptParser.extract(from: content)
        #expect(extracted.prose == "已转交对应负责人跟进。")
        #expect(extracted.capsules.count == 3)

        guard case .delegation(let legacy) = extracted.capsules[0],
              case .delegation(let enriched) = extracted.capsules[1],
              case .delegation(let asciiEnriched) = extracted.capsules[2] else {
            Issue.record("Expected three delegation capsules")
            return
        }

        #expect(legacy.targetName == "后端专家")
        #expect(legacy.managerId == "backend-lead")
        #expect(legacy.subject == "修复超时重试")
        #expect(legacy.collabId == "c1")
        #expect(legacy.taskId == nil)

        #expect(enriched.targetName == "iOS 专家")
        #expect(enriched.managerId == "ios-lead")
        #expect(enriched.subject == "适配实时席位面板")
        #expect(enriched.collabId == "c2")
        #expect(enriched.taskId == "task-42")

        #expect(asciiEnriched.targetName == "QA Bot")
        #expect(asciiEnriched.managerId == "qa_bot")
        #expect(asciiEnriched.subject == "跑回归测试")
        #expect(asciiEnriched.collabId == "c3")
        #expect(asciiEnriched.taskId == "t_99")
    }

    // MARK: - 2. Live Workers API Round-Trips

    @Test("LooperAPIClient live_workers/{list,read,send,stop,set_review} match /api/v1 wire contract")
    func liveWorkersAPIRoundTrips() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. live_workers/list (default review_enabled == false)
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/live_workers/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-42")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "coordinator_mode": "employee",
                        "coordinator_session_key": "task:web:task-42",
                        "review_enabled": false,
                        "global_review_enabled": false,
                        "task_review_override": null,
                        "workers": [
                          {
                            "dispatch_id": "disp-w1",
                            "task_id": "task-42",
                            "manager_id": "ios-lead",
                            "seat_key": "backend@w1",
                            "role_kind": "work",
                            "role_key": "backend",
                            "role_charter": "Implement live worker endpoints",
                            "title": "Backend Seat",
                            "state": "working",
                            "transport_mode": "duplex_chat",
                            "worktree_mode": "worktree",
                            "work_dir": "/tmp/worktree-w1",
                            "owned_paths": ["looper/api/live_workers.py"],
                            "turn_count": 3,
                            "cached_input_tokens": 8400,
                            "total_input_tokens": 10000,
                            "cache_hit_ratio": 0.84,
                            "review_mode": "async",
                            "review_verdict": null,
                            "last_reviewed_sha": null,
                            "fast_fix_rounds": 0,
                            "last_outcome": "running",
                            "last_summary": "Updating handlers and tests",
                            "files_modified": ["looper/api/live_workers.py"],
                            "keep_open": true,
                            "idle_expires_at": "2026-12-18T05:00:00Z",
                            "created_at": "2026-12-18T04:00:00Z",
                            "updated_at": "2026-12-18T04:15:00Z",
                            "ended_at": null
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. live_workers/read
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/read")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["dispatch_id"] as? String == "disp-w1")
                #expect(body?["limit"] as? Int == 50)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "worker": {
                          "dispatch_id": "disp-w1",
                          "task_id": "task-42",
                          "seat_key": "backend@w1",
                          "state": "idle",
                          "files_modified": ["looper/api/live_workers.py"],
                          "system_prompt": "You are live seat `backend@w1` (role=backend, kind=work, workspace=shared).\n"
                        },
                        "events": [
                          {"seq": 1, "kind": "tool", "text": "pytest tests/test_live_workers.py", "created_at": "2026-12-18T04:10:00Z"},
                          {"seq": 2, "kind": "result", "text": "12 passed", "created_at": "2026-12-18T04:11:00Z"}
                        ],
                        "room_messages": [
                          {"id": 7, "sender_seat": "operator", "kind": "steer", "body": "Also cover 404 case", "created_at": "2026-12-18T04:12:00Z"}
                        ]
                      }
                    }
                    """#
                )
            },
            // 3. live_workers/send (steer)
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/send")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-42")
                #expect(body?["to"] as? String == "backend@w1")
                #expect(body?["body"] as? String == "Add edge-case test")
                #expect(body?["delivery"] as? String == "steer")
                #expect(body?["interrupt"] as? Bool == false)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "to": "backend@w1",
                        "matched_dispatches": ["disp-w1"],
                        "delivery_mode": "steer",
                        "interrupt_status": "not_requested",
                        "message_id": 101
                      }
                    }
                    """#
                )
            },
            // 4. live_workers/send (interrupt)
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/send")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["delivery"] as? String == "interrupt")
                #expect(body?["interrupt"] as? Bool == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "to": "backend@w1",
                        "matched_dispatches": ["disp-w1"],
                        "delivery_mode": "interrupt",
                        "interrupt_status": "interrupted",
                        "message_id": 102
                      }
                    }
                    """#
                )
            },
            // 5. live_workers/stop (release)
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/stop")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-42")
                #expect(body?["dispatch_id"] as? String == "disp-w1")
                #expect(body?["action"] as? String == "release")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "stopped": [
                          {"dispatch_id": "disp-w1", "seat_key": "backend@w1", "state": "released"}
                        ]
                      }
                    }
                    """#
                )
            },
            // 6. live_workers/set_review (task override)
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/set_review")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["enabled"] as? Bool == true)
                #expect(body?["task_id"] as? String == "task-42")
                #expect(body?["apply_globally"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "review_enabled": true,
                        "global_review_enabled": false,
                        "task_review_override": true,
                        "reviewer_dispatch_id": "disp-r1"
                      }
                    }
                    """#
                )
            },
            // 7. live_workers/set_review (apply_globally: true)
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/set_review")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["enabled"] as? Bool == true)
                #expect(body?["apply_globally"] as? Bool == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "review_enabled": true,
                        "global_review_enabled": true,
                        "task_review_override": true,
                        "reviewer_dispatch_id": "disp-r1"
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let listed = try await client.listLiveWorkers(taskId: "task-42")
        #expect(listed.taskId == "task-42")
        #expect(listed.coordinatorMode == "employee")
        #expect(listed.coordinatorSessionKey == "task:web:task-42")
        #expect(listed.reviewEnabled == false)
        #expect(listed.globalReviewEnabled == false)
        #expect(listed.taskReviewOverride == nil)
        #expect(listed.workers.count == 1)
        #expect(listed.workers[0].seatKey == "backend@w1")
        #expect(listed.workers[0].isDuplex == true)
        #expect(listed.workers[0].turnCount == 3)
        #expect(listed.workers[0].cacheHitPercent == 84)
        #expect(listed.workers[0].ownedPaths == ["looper/api/live_workers.py"])
        #expect(listed.workers[0].systemPrompt == nil)

        let read = try await client.readLiveWorker(dispatchId: "disp-w1", limit: 50)
        // Defensive decoding fills safe defaults for omitted fields.
        #expect(read.worker.dispatchId == "disp-w1")
        #expect(read.worker.state == "idle")
        #expect(read.worker.turnCount == 0)
        #expect(read.worker.cacheHitPercent == nil)
        #expect(read.worker.systemPrompt == "You are live seat `backend@w1` (role=backend, kind=work, workspace=shared).\n")
        #expect(read.events.count == 2)
        #expect(read.events[1].text == "12 passed")
        #expect(read.roomMessages.count == 1)
        #expect(read.roomMessages[0].senderSeat == "operator")

        let steered = try await client.sendToLiveWorker(
            LiveWorkerSendRequest(
                taskId: "task-42",
                to: "backend@w1",
                body: "Add edge-case test",
                delivery: "steer",
                interrupt: false
            )
        )
        #expect(steered.deliveryMode == "steer")
        #expect(steered.matchedDispatches == ["disp-w1"])
        #expect(steered.messageId == 101)

        let interrupted = try await client.sendToLiveWorker(
            LiveWorkerSendRequest(
                taskId: "task-42",
                to: "backend@w1",
                body: "Switch approach immediately",
                delivery: "interrupt",
                interrupt: true
            )
        )
        #expect(interrupted.deliveryMode == "interrupt")
        #expect(interrupted.interruptStatus == "interrupted")
        #expect(interrupted.messageId == 102)

        let stopped = try await client.stopLiveWorker(
            LiveWorkerStopRequest(taskId: "task-42", dispatchId: "disp-w1", action: "release")
        )
        #expect(stopped.stopped.count == 1)
        #expect(stopped.stopped[0].state == "released")

        let taskReview = try await client.setLiveWorkerReview(
            SetLiveWorkerReviewRequest(enabled: true, taskId: "task-42")
        )
        #expect(taskReview.reviewEnabled == true)
        #expect(taskReview.globalReviewEnabled == false)
        #expect(taskReview.taskReviewOverride == true)
        #expect(taskReview.reviewerDispatchId == "disp-r1")

        let globalReview = try await client.setLiveWorkerReview(
            SetLiveWorkerReviewRequest(enabled: true, taskId: "task-42", applyGlobally: true)
        )
        #expect(globalReview.globalReviewEnabled == true)
        #expect(globalReview.reviewEnabled == true)
    }

    // MARK: - 3. Per-Task Digital Employee Sessions & Optional manager_id

    @Test("manager_sessions/{list,create,rename,archive,restore} decode task sessions and support optional manager_id")
    func managerSessionsTaskKindAndOptionalManagerId() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. manager_sessions/list with kind == "task"
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["manager_id"] as? String == "ios-lead")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "routing_enabled": true,
                        "sessions": [
                          {
                            "key": "task:web:task-42",
                            "kind": "task",
                            "name": "Ship Live Workers iOS",
                            "session_id": "task:web:task-42",
                            "state": "active",
                            "resident": true,
                            "cost_usd": 0.65,
                            "retired": false,
                            "task_id": "task-42",
                            "task_status": "running",
                            "coordinator_mode": "employee",
                            "active_worker_count": 2,
                            "total_worker_count": 3
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. create with manager_id
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/create")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["name"] as? String == "Employee Thread")
                #expect(body?["manager_id"] as? String == "ios-lead")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-emp-1","kind":"operator","name":"Employee Thread","session_id":"op-emp-1","state":"active"}}"#
                )
            },
            // 3. rename without manager_id -> omits key
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/rename")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-emp-1")
                #expect(body?["name"] as? String == "Renamed Thread")
                #expect(body?["manager_id"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-emp-1","kind":"operator","name":"Renamed Thread","session_id":"op-emp-1","state":"active"}}"#
                )
            },
            // 4. archive with manager_id
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/archive")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-emp-1")
                #expect(body?["manager_id"] as? String == "ios-lead")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-emp-1","kind":"operator","name":"Renamed Thread","session_id":"op-emp-1","state":"archived"}}"#
                )
            },
            // 5. restore with manager_id
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/restore")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-emp-1")
                #expect(body?["manager_id"] as? String == "ios-lead")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-emp-1","kind":"operator","name":"Renamed Thread","session_id":"op-emp-1","state":"active"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let sessions = try await client.listManagerSessions(managerId: "ios-lead")
        #expect(sessions.count == 1)
        let taskSession = sessions[0]
        #expect(taskSession.kind == "task")
        #expect(taskSession.isTaskSession == true)
        #expect(taskSession.isSelectableOperatorSession == true)
        #expect(taskSession.taskId == "task-42")
        #expect(taskSession.taskStatus == "running")
        #expect(taskSession.coordinatorMode == "employee")
        #expect(taskSession.activeWorkerCount == 2)
        #expect(taskSession.totalWorkerCount == 3)

        let created = try await client.createManagerSession(name: "Employee Thread", managerId: "ios-lead")
        #expect(created.sessionId == "op-emp-1")

        let renamed = try await client.renameManagerSession(sessionId: "op-emp-1", name: "Renamed Thread")
        #expect(renamed.name == "Renamed Thread")

        let archived = try await client.archiveManagerSession(sessionId: "op-emp-1", managerId: "ios-lead")
        #expect(archived.isArchived == true)

        let restored = try await client.restoreManagerSession(sessionId: "op-emp-1", managerId: "ios-lead")
        #expect(restored.isArchived == false)
    }

    // MARK: - 4. LooperStore Read-Only Guard for Live Workers

    @Test("LooperStore enforces read-only pairing guard on live worker write actions")
    @MainActor
    func storeEnforcesReadOnlyGuardOnLiveWorkerWrites() async throws {
        let (readOnlyProfile, tokenStore) = try makeProfileAndStore(scope: .readOnly)
        let profileStore = InMemoryServerProfileStore(profiles: [readOnlyProfile], activeId: readOnlyProfile.id)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { profile, ts in
                LooperAPIClient(profile: profile, tokenStore: ts)
            }
        )

        do {
            _ = try await store.sendToLiveWorker(taskId: "task-42", to: "backend@w1", body: "hi")
            Issue.record("Expected deviceReadOnly error on sendToLiveWorker")
        } catch let error as LooperAPIError {
            if case .deviceReadOnly = error {
                // Expected
            } else {
                Issue.record("Unexpected LooperAPIError: \(error)")
            }
        }

        do {
            _ = try await store.stopLiveWorker(taskId: "task-42", dispatchId: "disp-w1", action: "release")
            Issue.record("Expected deviceReadOnly error on stopLiveWorker")
        } catch let error as LooperAPIError {
            if case .deviceReadOnly = error {
                // Expected
            } else {
                Issue.record("Unexpected LooperAPIError: \(error)")
            }
        }

        do {
            _ = try await store.setLiveWorkerReview(enabled: true, taskId: "task-42")
            Issue.record("Expected deviceReadOnly error on setLiveWorkerReview")
        } catch let error as LooperAPIError {
            if case .deviceReadOnly = error {
                // Expected
            } else {
                Issue.record("Unexpected LooperAPIError: \(error)")
            }
        }
    }

    // MARK: - 5. End-to-End Steer Request Construction via LooperStore -> LooperAPIClient

    @Test("LooperStore.sendMidTurnSteer constructs valid /api/v1/live_workers/send wire payloads through LooperAPIClient")
    @MainActor
    func storeSendMidTurnSteerBuildsValidWirePayloadViaAPIClient() async throws {
        let validServerKinds: Set<String> = ["instruct", "status", "question", "review", "note"]
        let validServerDeliveries: Set<String> = ["steer", "queue"]
        let allowedKeys: Set<String> = ["task_id", "to", "body", "kind", "delivery", "interrupt"]

        let (profile, tokenStore) = try makeProfileAndStore(scope: .full)
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/live_workers/send")
                let rawBody = try #require(request.httpBody)
                let body = try #require(try JSONSerialization.jsonObject(with: rawBody) as? [String: Any])
                #expect(Set(body.keys).isSubset(of: allowedKeys))
                let kind = try #require(body["kind"] as? String)
                let delivery = try #require(body["delivery"] as? String)
                #expect(validServerKinds.contains(kind))
                #expect(kind == LiveWorkerMessageKind.instruct.rawValue)
                #expect(validServerDeliveries.contains(delivery))
                #expect(delivery == "steer")
                #expect(body["interrupt"] as? Bool == false)
                #expect(body["task_id"] as? String == "task-42")
                #expect(body["to"] as? String == "disp-w1")
                #expect(body["body"] as? String == "Add edge-case test")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "to": "disp-w1",
                        "matched_dispatches": ["disp-w1"],
                        "delivery_mode": "steered",
                        "interrupt_status": "steered",
                        "message_id": 301
                      }
                    }
                    """#
                )
            },
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/live_workers/send")
                let rawBody = try #require(request.httpBody)
                let body = try #require(try JSONSerialization.jsonObject(with: rawBody) as? [String: Any])
                #expect(Set(body.keys).isSubset(of: allowedKeys))
                #expect(body["kind"] as? String == LiveWorkerMessageKind.instruct.rawValue)
                #expect(body["delivery"] as? String == "queue")
                #expect(body["interrupt"] as? Bool == false)
                #expect(body["to"] as? String == "disp-w1")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "task-42",
                        "to": "disp-w1",
                        "matched_dispatches": ["disp-w1"],
                        "delivery_mode": "queued_after_turn",
                        "fallback_reason": "worker_idle",
                        "interrupt_status": "queued",
                        "message_id": 302
                      }
                    }
                    """#
                )
            },
        ])

        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { p, ts in
                LooperAPIClient(profile: p, tokenStore: ts, session: mock)
            }
        )

        let steered = try await store.sendMidTurnSteer(
            taskId: "task-42",
            dispatchId: "disp-w1",
            message: "Add edge-case test",
            deliveryMode: .steer
        )
        #expect(steered.deliveryMode == .steer)
        #expect(steered.dispatchId == "disp-w1")
        #expect(steered.messageId == 301)

        let queued = try await store.sendMidTurnSteer(
            taskId: "task-42",
            dispatchId: "disp-w1",
            message: "Follow up after current turn",
            deliveryMode: .queued
        )
        #expect(queued.deliveryMode == .queued)
        #expect(queued.fallbackReason == "worker_idle")
        #expect(queued.messageId == 302)
    }
}
