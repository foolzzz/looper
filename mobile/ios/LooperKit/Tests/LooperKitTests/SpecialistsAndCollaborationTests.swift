import Foundation
import Testing
@testable import LooperKit

@Suite("Resident Specialists, Direct Chat, Consensus & 4-Dimension Collaboration Scorecard")
struct SpecialistsAndCollaborationTests {
    private func makeProfileAndStore(
        scope: DeviceScope = .full,
        token: String = "looper_dev_specialists"
    ) throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Studio Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: "dev-spec-01",
            scope: scope
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    @Test("specialists/{list,get,direct_chat/close} obey closed schemas and map 409 worktree_dirty to typed error")
    func specialistsAndDirectChatCloseRoundTrip() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. specialists/list
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/specialists/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["scope"] as? String == "all")
                #expect(body?["status"] as? String == "active")
                #expect(body?["include_global"] == nil)
                #expect(body?["include_archived"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "specialists": [
                          {
                            "id": "spec-backend",
                            "scope": "project",
                            "project_id": "proj-core",
                            "slug": "backend-api",
                            "display_name": "Backend Specialist",
                            "role_kind": "work",
                            "role_key": "backend",
                            "charter": "Own v1 HTTP endpoints and DB migrations.",
                            "owned_paths": ["looper/agents/", "looper/db/"],
                            "status": "active",
                            "direct_chat_enabled": true,
                            "memory_version": 4,
                            "memory_updated_at": "2026-12-18T11:00:00Z",
                            "has_pending_draft": false,
                            "active_dispatch_count": 1,
                            "active_direct_chat_dispatch_id": "disp-dc-1",
                            "active_direct_chat_session_id": "worker-chat:disp-dc-1"
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. specialists/get
            { request in
                #expect(request.url?.path == "/api/v1/specialists/get")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["specialist_id"] as? String == "spec-backend")
                #expect(body?["revisions_limit"] as? Int == 10)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "specialist": {
                          "id": "spec-backend",
                          "scope": "project",
                          "project_id": "proj-core",
                          "slug": "backend-api",
                          "display_name": "Backend Specialist",
                          "role_kind": "work",
                          "charter": "Own v1 HTTP endpoints.",
                          "owned_paths": ["looper/agents/"]
                        },
                        "memory": {
                          "specialist_id": "spec-backend",
                          "version": 4,
                          "sections": {
                            "architecture_map": "v1_domains/ maps closed schemas.",
                            "build_test_commands": "uv run --extra test pytest"
                          },
                          "rendered_markdown": "## Architecture\nv1_domains/ maps closed schemas.",
                          "content_sha256": "deadbeef",
                          "updated_by": "distiller"
                        },
                        "revisions": [
                          {
                            "id": 9,
                            "specialist_id": "spec-backend",
                            "version": 4,
                            "base_version": 3,
                            "state": "applied",
                            "sections": {"architecture_map": "v1_domains/"},
                            "diff_summary": "Added specialists route notes"
                          }
                        ],
                        "active_dispatches": [],
                        "active_direct_chat_dispatch_id": "disp-dc-1",
                        "active_direct_chat_session_id": "worker-chat:disp-dc-1"
                      }
                    }
                    """#
                )
            },
            // 3. direct_chat/close -> 409 worktree_dirty
            { request in
                #expect(request.url?.path == "/api/v1/specialists/direct_chat/close")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["dispatch_id"] as? String == "disp-dc-1")
                #expect(body?["force"] as? Bool == false)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 409,
                    json: #"""
                    {
                      "status": "error",
                      "error": {
                        "code": "conflict",
                        "message": "direct-chat worktree has uncommitted changes",
                        "details": {
                          "reason": "worktree_dirty",
                          "branch": "looper/spec-backend-disp-dc-1",
                          "dirty_files": ["M looper/api.py", "?? notes.txt"],
                          "unmerged_commits": ["1a2b3c4 wip fix"],
                          "worktree_path": "/tmp/looper-wt/disp-dc-1"
                        }
                      }
                    }
                    """#
                )
            },
            // 4. direct_chat/close with force: true -> 200 ok
            { request in
                #expect(request.url?.path == "/api/v1/specialists/direct_chat/close")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["dispatch_id"] as? String == "disp-dc-1")
                #expect(body?["force"] as? Bool == true)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "dispatch_id": "disp-dc-1",
                        "state": "released",
                        "worktree_removed": true
                      }
                    }
                    """#
                )
            }
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let specialists = try await client.listSpecialists(scope: "all", status: "active")
        #expect(specialists.count == 1)
        #expect(specialists[0].id == "spec-backend")
        #expect(specialists[0].memoryVersion == 4)
        #expect(specialists[0].activeDirectChatDispatchId == "disp-dc-1")
        #expect(specialists[0].activeDirectChatSessionId == "worker-chat:disp-dc-1")

        let detail = try await client.getSpecialist(specialistId: "spec-backend", revisionsLimit: 10)
        #expect(detail.specialist.displayName == "Backend Specialist")
        #expect(detail.memory?.version == 4)
        #expect(detail.revisions.count == 1)
        #expect(detail.activeDirectChatDispatchId == "disp-dc-1")

        do {
            _ = try await client.closeDirectChat(dispatchId: "disp-dc-1", force: false)
            Issue.record("Expected worktreeDirty error on 409 conflict")
        } catch let error as LooperAPIError {
            guard case .worktreeDirty(let conflict) = error else {
                Issue.record("Expected .worktreeDirty, got \(error)")
                return
            }
            #expect(conflict.branch == "looper/spec-backend-disp-dc-1")
            #expect(conflict.dirtyFiles == ["M looper/api.py", "?? notes.txt"])
            #expect(conflict.unmergedCommits == ["1a2b3c4 wip fix"])
            #expect(conflict.worktreePath == "/tmp/looper-wt/disp-dc-1")
        }

        let closed = try await client.closeDirectChat(dispatchId: "disp-dc-1", force: true)
        #expect(closed.dispatchId == "disp-dc-1")
        #expect(closed.state == "released")
        #expect(closed.worktreeRemoved == true)
    }

    @Test("operator_chat/send encodes specialist and live_worker targets with steer/queue delivery")
    func sendOperatorChatTargets() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. specialist with project_id + steer
            { request in
                #expect(request.url?.path == "/api/v1/operator_chat/send")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                let target = body?["target"] as? [String: Any]
                #expect(body?["text"] as? String == "Audit schema changes")
                #expect(body?["delivery"] as? String == "steer")
                #expect(target?["kind"] as? String == "specialist")
                #expect(target?["specialist_id"] as? String == "spec-backend")
                #expect(target?["project_id"] as? String == "proj-core")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"correlation_id":"corr-spec-1"}}"#
                )
            },
            // 2. global specialist omits project_id + queue
            { request in
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                let target = body?["target"] as? [String: Any]
                #expect(body?["delivery"] as? String == "queue")
                #expect(target?["kind"] as? String == "specialist")
                #expect(target?["specialist_id"] as? String == "spec-global")
                #expect(target?["project_id"] == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"correlation_id":"corr-spec-2"}}"#
                )
            },
            // 3. live_worker target
            { request in
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                let target = body?["target"] as? [String: Any]
                #expect(target?["kind"] as? String == "live_worker")
                #expect(target?["dispatch_id"] as? String == "disp-w9")
                #expect(body?["delivery"] as? String == "steer")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"correlation_id":"corr-lw-1"}}"#
                )
            }
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let r1 = try await client.sendOperatorChat(
            text: "Audit schema changes",
            target: .specialist(specialistId: "spec-backend", projectId: "proj-core"),
            delivery: .steer
        )
        #expect(r1.correlationId == "corr-spec-1")

        let r2 = try await client.sendOperatorChat(
            text: "Summarize pitfalls",
            target: .specialist(specialistId: "spec-global", projectId: nil),
            delivery: .queue
        )
        #expect(r2.correlationId == "corr-spec-2")

        let r3 = try await client.sendOperatorChat(
            text: "Add missing unit test",
            target: .liveWorker(dispatchId: "disp-w9"),
            delivery: .steer
        )
        #expect(r3.correlationId == "corr-lw-1")
    }

    @Test("live_workers/list decodes consensus concerns, task_collaboration decodes 4-dim scorecard, and TaskSummary decodes coordinator_mode")
    func consensusScorecardAndCoordinatorMode() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. live_workers/list with consensus
            { request in
                #expect(request.url?.path == "/api/v1/live_workers/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-90",
                        "coordinator_mode": "employee",
                        "coordinator_session_key": "task:web:t-90",
                        "review_enabled": true,
                        "global_review_enabled": false,
                        "task_review_override": true,
                        "consensus": {
                          "ready": false,
                          "agreed_seats": ["web"],
                          "working_seats": ["backend"],
                          "open_concerns": [
                            {
                              "thread_id": 5,
                              "message_id": 19,
                              "from": "reviewer",
                              "to": ["backend"],
                              "body_preview": "Need lock around resume path"
                            }
                          ]
                        },
                        "workers": []
                      }
                    }
                    """#
                )
            },
            // 2. metrics/task_collaboration
            { request in
                #expect(request.url?.path == "/api/v1/metrics/task_collaboration")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "t-90")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-90",
                        "coordinator_mode": "employee",
                        "status": "running",
                        "delivery_speed": {
                          "end_to_end_wall_clock_ms": 95000,
                          "active_wall_clock_ms": 40000,
                          "first_worker_queue_ms": 1200,
                          "effective_concurrency_ratio": 2.35
                        },
                        "collaboration_autonomy": {
                          "room_message_count": 11,
                          "peer_message_count": 7,
                          "peer_resolution_rate": 0.75,
                          "circuit_break_count": 1,
                          "ignored_mention_rate": 0.0,
                          "consensus_status": {
                            "ready": false,
                            "agreed_seats": ["web"],
                            "working_seats": ["backend"],
                            "open_concerns_count": 1
                          },
                          "human_interventions": 0
                        },
                        "quality": {
                          "first_pass_rate": 0.5,
                          "total_fast_fix_rounds": 1,
                          "review_rejections": 0,
                          "has_alerts": true
                        },
                        "cost_efficiency": {
                          "coordination_tax_pct": 14.2,
                          "total_cost_usd": 0.38,
                          "wasted_work_pct": 4.5,
                          "prompt_cache_hit_rate": 0.86
                        }
                      }
                    }
                    """#
                )
            },
            // 3. tasks/detail with coordinator_mode
            { request in
                #expect(request.url?.path == "/api/v1/tasks/detail")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-90",
                        "name": "Autonomous Room Task",
                        "status": "running",
                        "coordinator_mode": "employee",
                        "steps": []
                      }
                    }
                    """#
                )
            }
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: tokenStore, session: mock)

        let lw = try await client.listLiveWorkers(taskId: "t-90")
        #expect(lw.consensus?.ready == false)
        #expect(lw.consensus?.agreedSeats == ["web"])
        #expect(lw.consensus?.workingSeats == ["backend"])
        #expect(lw.consensus?.openConcerns.count == 1)
        #expect(lw.consensus?.openConcerns[0].from == "reviewer")

        let card = try await client.fetchTaskCollaboration(taskId: "t-90")
        #expect(card.taskId == "t-90")
        #expect(card.deliverySpeed.effectiveConcurrencyRatio == 2.35)
        #expect(card.collaborationAutonomy.circuitBreakCount == 1)
        #expect(card.collaborationAutonomy.consensusStatus?.openConcernsCount == 1)
        #expect(card.costEfficiency.coordinationTaxPct == 14.2)
        #expect(card.costEfficiency.promptCacheHitRate == 0.86)
        #expect(card.hasAlerts == true)

        let detail = try await client.fetchTaskDetail(taskId: "t-90")
        #expect(detail.coordinatorMode == "employee")
        #expect(detail.steps.isEmpty)

        // Resilient decoding against sparse/legacy scorecard JSON
        let sparseData = Data(#"{"task_id":"t-old","coordinator_mode":"planner","status":"completed"}"#.utf8)
        let sparse = try JSONDecoder().decode(TaskCollaborationScorecard.self, from: sparseData)
        #expect(sparse.taskId == "t-old")
        #expect(sparse.hasAlerts == false)
        #expect(sparse.deliverySpeed.effectiveConcurrencyRatio == 0)
    }

    @Test("LooperStore enforces read-only pairing guard on specialist direct chat writes and degrades cleanly on 404")
    @MainActor
    func storeGuardsAnd404Fallback() async throws {
        let (profile, tokenStore) = try makeProfileAndStore(scope: .readOnly)
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.path == "/api/v1/specialists/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"status":"error","error":{"code":"not_found","message":"unknown endpoint"}}"#
                )
            }
        ])

        let suiteName = "looper.tests.specialists.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suiteName)!
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            userDefaults: defaults,
            clientFactory: { prof, ts in
                LooperAPIClient(profile: prof, tokenStore: ts, session: mock)
            }
        )

        await store.refreshSpecialists()
        #expect(store.specialistsSupported == false)
        #expect(store.specialists.isEmpty)
        #expect(store.lastErrorMessage == nil)

        await #expect(throws: LooperAPIError.deviceReadOnly("")) {
            _ = try await store.closeSpecialistDirectChat(dispatchId: "disp-1", force: false)
        }
        await #expect(throws: LooperAPIError.deviceReadOnly("")) {
            _ = try await store.sendOperatorChat(
                text: "hi",
                target: .specialist(specialistId: "spec-1", projectId: nil),
                delivery: .steer
            )
        }
    }
}
