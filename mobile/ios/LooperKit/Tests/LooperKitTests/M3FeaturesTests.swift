import Foundation
import Testing
@testable import LooperKit

@Suite("M3 Models, API Client, 202 Confirmation & Direct-Promotion Timer")
struct M3FeaturesTests {
    private func makeProfileAndStore(token: String = "looper_dev_m3token") throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Dev Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: "dev-m3device01",
            scope: .full
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    @Test("Managers, sessions, fork, and steer message API shapes match /api/v1 contracts")
    func managerSessionsForkAndSteerAPIs() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. managers.list
            { request in
                #expect(request.url?.path == "/api/v1/managers/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "managers": [
                          {
                            "id": "manager",
                            "name": "Default Manager",
                            "description": "Primary coordinator",
                            "enabled": true,
                            "builtin": true,
                            "routing_mode": "global",
                            "state": {"running": true, "busy": false, "healthy": true, "sync": "ok"},
                            "spend": {"today_usd": 1.25, "last_7d_usd": 8.40, "runs_today": 4}
                          }
                        ],
                        "max_enabled": 10
                      }
                    }
                    """#
                )
            },
            // 2. manager_sessions.list
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/list")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["manager_id"] as? String == "manager-ops")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "routing_enabled": true,
                        "sessions": [
                          {
                            "key": "operator:web:op-111",
                            "kind": "operator",
                            "name": "Release Ops",
                            "session_id": "op-111",
                            "state": "active",
                            "resident": true,
                            "cost_usd": 0.42,
                            "retired": false
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 3. manager_sessions.create
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/create")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["name"] as? String == "iOS Sprint")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-222","kind":"operator","name":"iOS Sprint","session_id":"op-222","state":"active","resident":false,"retired":false}}"#
                )
            },
            // 4. manager_sessions.rename
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/rename")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-222")
                #expect(body?["name"] as? String == "iOS M3")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-222","kind":"operator","name":"iOS M3","session_id":"op-222","state":"active","resident":false,"retired":false,"previous_name":"iOS Sprint"}}"#
                )
            },
            // 5. manager_sessions.archive
            { request in
                #expect(request.url?.path == "/api/v1/manager_sessions/archive")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-222")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"key":"operator:web:op-222","kind":"operator","name":"iOS M3","session_id":"op-222","state":"archived","resident":false,"retired":false}}"#
                )
            },
            // 6. operator_chat.fork_session
            { request in
                #expect(request.url?.path == "/api/v1/operator_chat/fork_session")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["session_id"] as? String == "op-111")
                #expect(body?["title"] as? String == "Branch A")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"session_id":"op-fork-99","manager":"manager","source_session_id":"op-111","copied_count":6,"title":"Branch A"}}"#
                )
            },
            // 7. operator_chat.send with delivery=steer
            { request in
                #expect(request.url?.path == "/api/v1/operator_chat/send")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["text"] as? String == "Focus on failing tests first")
                #expect(body?["delivery"] as? String == "steer")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"correlation_id":"corr-steer-1"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        let managers = try await client.listManagers()
        #expect(managers.count == 1)
        #expect(managers[0].id == "manager")
        #expect(managers[0].spend?.todayUsd == 1.25)

        let sessions = try await client.listManagerSessions(managerId: "manager-ops")
        #expect(sessions.count == 1)
        #expect(sessions[0].sessionId == "op-111")
        #expect(sessions[0].resident == true)

        let created = try await client.createManagerSession(name: "iOS Sprint")
        #expect(created.sessionId == "op-222")

        let renamed = try await client.renameManagerSession(sessionId: "op-222", name: "iOS M3")
        #expect(renamed.name == "iOS M3")

        let archived = try await client.archiveManagerSession(sessionId: "op-222")
        #expect(archived.isArchived == true)

        let forked = try await client.forkOperatorSession(sessionId: "op-111", title: "Branch A")
        #expect(forked.sessionId == "op-fork-99")
        #expect(forked.copiedCount == 6)

        let sent = try await client.sendOperatorMessage(
            text: "Focus on failing tests first",
            sessionId: "op-fork-99",
            delivery: .steer
        )
        #expect(sent.correlationId == "corr-steer-1")
    }

    @Test("Task workspace Diff, Files, Git Status, and PR Status APIs decode accurately")
    func taskWorkspaceAPIs() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. tasks.diff
            { request in
                #expect(request.url?.path == "/api/v1/tasks/diff")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-88",
                        "kind": "ok",
                        "scope": "task_branch",
                        "files": [
                          {
                            "path": "Sources/App.swift",
                            "status": "modified",
                            "old_path": null,
                            "binary": false,
                            "truncated": false,
                            "additions": 4,
                            "deletions": 1,
                            "patch": "@@ -1,2 +1,5 @@\n-old\n+new"
                          }
                        ],
                        "truncated": false,
                        "reason": null
                      }
                    }
                    """#
                )
            },
            // 2. tasks.files_list (with client-side prefix filter)
            { request in
                #expect(request.url?.path == "/api/v1/tasks/files_list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-88",
                        "kind": "ok",
                        "entries": [
                          {"path": "Sources", "kind": "dir", "size": 0},
                          {"path": "Sources/App.swift", "kind": "file", "size": 1024},
                          {"path": "README.md", "kind": "file", "size": 200}
                        ],
                        "truncated": false,
                        "reason": null
                      }
                    }
                    """#
                )
            },
            // 3. tasks.file_read
            { request in
                #expect(request.url?.path == "/api/v1/tasks/file_read")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["path"] as? String == "Sources/App.swift")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-88",
                        "kind": "ok",
                        "path": "Sources/App.swift",
                        "encoding": "utf-8",
                        "mime_type": "text/plain",
                        "content": "import SwiftUI\n",
                        "size": 15,
                        "truncated": false,
                        "binary": false,
                        "reason": null
                      }
                    }
                    """#
                )
            },
            // 4. tasks.git_status
            { request in
                #expect(request.url?.path == "/api/v1/tasks/git_status")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-88",
                        "kind": "ok",
                        "branch": "codex/feat-x",
                        "base_branch": "main",
                        "ahead": 2,
                        "behind": 0,
                        "files": [{"path": "Sources/App.swift", "status": "modified", "staged": true}],
                        "commits": [{"sha": "abc1234", "subject": "Add feature", "author": "dev", "at": "2026-12-15T00:00:00Z"}],
                        "reason": null
                      }
                    }
                    """#
                )
            },
            // 5. tasks.pr_status
            { request in
                #expect(request.url?.path == "/api/v1/tasks/pr_status")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "task_id": "t-88",
                        "kind": "ok",
                        "pr": {
                          "number": 999,
                          "url": "https://github.com/example/repo/pull/999",
                          "title": "Add M3 workspace",
                          "state": "OPEN",
                          "merge_state_status": "UNSTABLE",
                          "head_ref": "codex/feat-x",
                          "base_ref": "main"
                        },
                        "checks": [
                          {"name": "unit-tests", "state": "FAILURE", "bucket": "fail", "link": null, "description": "1 failed", "log_snippet": "AssertionError"}
                        ],
                        "review_comments": [],
                        "reason": null
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        let diff = try await client.fetchTaskDiff(taskId: "t-88")
        #expect(diff.files.count == 1)
        #expect(diff.files[0].additions == 4)

        let filteredFiles = try await client.listTaskFiles(taskId: "t-88", path: "Sources")
        #expect(filteredFiles.entries.count == 2)
        #expect(filteredFiles.entries.allSatisfy { $0.path.hasPrefix("Sources") })

        let content = try await client.readTaskFile(taskId: "t-88", path: "Sources/App.swift")
        #expect(content.content == "import SwiftUI\n")

        let git = try await client.fetchTaskGitStatus(taskId: "t-88")
        #expect(git.branch == "codex/feat-x")
        #expect(git.ahead == 2)
        #expect(git.commits.first?.sha == "abc1234")

        let pr = try await client.fetchTaskPRStatus(taskId: "t-88")
        #expect(pr.pr?.number == 999)
        #expect(pr.failingChecks.count == 1)
        #expect(pr.failingChecks[0].logSnippet == "AssertionError")
    }

    @Test("Desktop approvals, cost holds, 202 needs_confirmation, and test_push work end-to-end")
    func desktopApprovalsCostHolds202AndTestPush() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. browser.desktop_pending_list
            { request in
                #expect(request.url?.path == "/api/v1/browser/desktop_pending_list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "grants": [
                          {"grant_request_id": "gr-1", "bundle_id": "com.apple.Safari", "scope": "session", "owner_key": "o1", "expires_at": 1700000100}
                        ],
                        "confirmations": [
                          {"confirmation_id": "dc-1", "binding_hash": "bh-1", "effect": "click", "bundle_id": "com.apple.Terminal", "ref": "btn-1", "role": "AXButton", "is_secure": false, "requires_foreground": true, "model_stated_purpose": "Run build", "bound_arguments": {}, "owner_key": "o1", "expires_at": 1700000200}
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. approve once -> desktop_confirm
            { request in
                #expect(request.url?.path == "/api/v1/browser/desktop_confirm")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["confirmation_id"] as? String == "dc-1")
                #expect(body?["decision"] as? String == "approve")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"status":"approved","confirmed":true,"approved_by_operator":true}}"#
                )
            },
            // 3. deny grant -> desktop_grant_decide
            { request in
                #expect(request.url?.path == "/api/v1/browser/desktop_grant_decide")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["grant_request_id"] as? String == "gr-1")
                #expect(body?["decision"] as? String == "reject")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"status":"rejected","approved_by_operator":false}}"#
                )
            },
            // 4. releaseCostHold -> cost_holds.list then cost_holds.decide returning 202 needs_confirmation
            { request in
                #expect(request.url?.path == "/api/v1/cost_holds/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"holds":[{"id":77,"scope":"task","scope_ref":"t-cost","currency":"USD","limit_usd":5.0,"spent_usd":5.1,"reason":"cap","state":"pending","task_ids":["t-cost"],"created_at":"2026-12-15T00:00:00Z"}]}}"#
                )
            },
            { request in
                #expect(request.url?.path == "/api/v1/cost_holds/decide")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 202,
                    json: #"{"status":"needs_confirmation","confirmation_id":"conf-cost-77","expires_in_seconds":300,"impact":"Continue spend hold C-77?"}"#
                )
            },
            // 5. confirmAction -> POST /api/v1/confirm
            { request in
                #expect(request.url?.path == "/api/v1/confirm")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["confirmation_id"] as? String == "conf-cost-77")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"confirmed":true}}"#
                )
            },
            // 6. mobile_devices.test_push
            { request in
                #expect(request.url?.path == "/api/v1/mobile_devices/test_push")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["device_id"] as? String == "dev-m3device01")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"dry_run":false,"attempted":1,"sent":1,"failed":0,"skipped":0,"results":[{"device_id":"dev-m3device01","status":"sent","apns_status":200,"error_code":"","token_cleared":false}]}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        let approvals = try await client.listDesktopApprovals()
        #expect(approvals.count == 2)
        #expect(approvals[0].kind == "grant")
        #expect(approvals[1].kind == "action")
        #expect(approvals[1].requiresForeground == true)

        let approved = try await client.approveDesktopApproval(id: "dc-1", scope: .once, kind: "action", bindingHash: "bh-1")
        #expect(approved.confirmed == true)

        let denied = try await client.denyDesktopApproval(id: "gr-1", kind: "grant")
        #expect(denied.approvedByOperator == false)

        do {
            try await client.releaseCostHold(taskId: "t-cost")
            Issue.record("Expected 202 needs_confirmation error")
        } catch let error as LooperAPIError {
            let challenge = try #require(error.confirmationChallenge)
            #expect(challenge.confirmationId == "conf-cost-77")
            #expect(challenge.impact == "Continue spend hold C-77?")
            _ = try await client.confirmAction(id: challenge.confirmationId)
        }

        let pushRes = try await client.sendTestPush(deviceId: "dev-m3device01")
        #expect(pushRes.sent == 1)
    }

    @Test("PushNotificationRoute parses desktop_approval and silent dismiss payloads")
    func parsesDesktopApprovalAndDismissRoutes() {
        let desktopUserInfo: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-desk",
                "event_kind": "desktop_approval",
                "entity_id": "dc-42",
                "bundle_id": "com.apple.Safari",
            ],
        ]
        #expect(
            PushNotificationRoute.parse(userInfo: desktopUserInfo)
                == PushNotificationRoute.desktopApproval(id: "dc-42", deviceId: "dev-desk")
        )

        let dismissUserInfo: [AnyHashable: Any] = [
            "aps": ["content-available": 1],
            "looper": [
                "device_id": "dev-desk",
                "event_kind": "dismiss",
                "dismiss_entity_id": "gate-88",
            ],
        ]
        #expect(
            PushNotificationRoute.parse(userInfo: dismissUserInfo)
                == PushNotificationRoute.dismiss(entityId: "gate-88", deviceId: "dev-desk")
        )
    }

    @Test("LooperStore periodic direct-promotion timer probes direct LAN while on Relay and promotes silently")
    @MainActor
    func storeDirectPromotionTimerPromotesFromRelayToDirect() async throws {
        let lanURL = URL(string: "https://192.168.1.50:8767")!
        let relayURL = URL(string: "https://studio.relay.example.com")!
        let server = try ServerProfile(
            name: "Studio Mac",
            endpoints: [
                try ServerEndpoint(url: lanURL, kind: .directLAN),
                try ServerEndpoint(url: relayURL, kind: .relay),
            ],
            deviceId: "dev-promo-01"
        )
        let tokenStore = InMemoryTokenStore(initial: [server.tokenKey: "looper_dev_promo"])
        let profileStore = InMemoryServerProfileStore(profiles: [server], activeId: server.id)

        // Use zero dwell/spacing for deterministic fast timer test (requires 3 consecutive fast probes).
        let fastPolicy = EndpointHysteresisPolicy(
            requiredConsecutiveSuccesses: 3,
            maxDirectLatencyMs: 500.0,
            minProbeSpacingSeconds: 0.0,
            fallbackDwellCooldownSeconds: 0.0
        )
        let tracker = EndpointHysteresisTracker(policy: fastPolicy, initialMode: .relay)
        let connectionManager = ConnectionManager(
            lanProbeTimeoutSeconds: 0.5,
            remoteProbeTimeoutSeconds: 1.0,
            hysteresisTracker: tracker
        )

        let stub = StubLooperClient(
            deviceId: server.deviceId,
            bootstrapSnapshot: BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "promo:2")
        )
        // Initial bootstrap connects via Relay.
        stub.resolvedEndpointResult = .success((
            url: relayURL,
            snapshot: BootstrapSnapshot(serverVersion: "2.16.0", eventSeq: "promo:1")
        ))

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            networkMonitor: StubNetworkPathMonitor(initialInterface: .wifi),
            connectionManager: connectionManager,
            directPromotionProbeIntervalNanoseconds: 15_000_000, // 15ms for unit test
            clientFactory: { _, _ in stub }
        )

        await store.refreshBootstrap()
        #expect(store.connectionState == .connected)
        #expect(store.activeEndpointURL == relayURL)
        #expect(store.isDirectPromotionTimerRunning == true)

        // Wait for >= 3 periodic timer ticks (~15ms each) to promote back to Direct LAN.
        // Poll up to 2.0s so slower hosted CI runners do not flake on a fixed short sleep.
        for _ in 0..<80 {
            if !store.isDirectPromotionTimerRunning && store.directPromotionProbeCount >= 3 {
                break
            }
            try await Task.sleep(nanoseconds: 25_000_000)
        }

        #expect(store.directPromotionProbeCount >= 3)
        #expect(store.lastPromotionDecision == .promoteToDirect)
        #expect(store.activeEndpointURL == lanURL)
        #expect(store.isDirectPromotionTimerRunning == false)
        #expect(stub.directBootstrapCalls.contains(where: { $0.url == lanURL }))
        store.stopDirectPromotionTimer()
    }
}
