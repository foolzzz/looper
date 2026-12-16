import Foundation
import Testing
@testable import LooperKit

/// Thread-safe mock URLSession capturing every outgoing request and returning queued responses.
final class MockURLSession: URLSessionProtocol, @unchecked Sendable {
    private let lock = NSLock()
    private var handlers: [@Sendable (URLRequest) throws -> (Data, HTTPURLResponse)]
    private var captured: [URLRequest] = []

    init(handlers: [@Sendable (URLRequest) throws -> (Data, HTTPURLResponse)]) {
        self.handlers = handlers
    }

    var requests: [URLRequest] {
        lock.lock()
        defer { lock.unlock() }
        return captured
    }

    func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        let handler: @Sendable (URLRequest) throws -> (Data, HTTPURLResponse) = lock.withLock {
            captured.append(request)
            precondition(!handlers.isEmpty, "Unexpected HTTP request: \(request.url?.absoluteString ?? "nil")")
            return handlers.removeFirst()
        }
        return try handler(request)
    }

    static func jsonResponse(url: URL, statusCode: Int = 200, json: String) -> (Data, HTTPURLResponse) {
        let data = Data(json.utf8)
        let response = HTTPURLResponse(
            url: url,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
        return (data, response)
    }
}

actor FlagRecorder {
    private(set) var triggeredCount = 0
    func record() { triggeredCount += 1 }
}

@Suite("LooperAPIClient")
struct LooperAPIClientTests {
    private func makeProfileAndStore(token: String = "looper_dev_secret123") throws -> (ServerProfile, InMemoryTokenStore) {
        let profile = try ServerProfile(
            name: "Dev Mac",
            baseURL: URL(string: "https://looper.example.com")!,
            deviceId: "dev-aabbccddeeff",
            scope: .full
        )
        let store = InMemoryTokenStore()
        try store.save(token: token, forKey: profile.tokenKey)
        return (profile, store)
    }

    @Test("Exchanges pairing code without Authorization header and decodes device credentials")
    func pairExchange() async throws {
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/mobile/pair/exchange")
                #expect(request.value(forHTTPHeaderField: "Authorization") == nil)
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: """
                    {
                      "status": "ok",
                      "result": {
                        "device_id": "dev-112233445566",
                        "device_token": "looper_dev_tokenxyz",
                        "scope": "full",
                        "server_version": "0.18.0",
                        "server_name": "Studio Mac"
                      }
                    }
                    """
                )
            },
        ])
        let client = LooperAPIClient(profile: nil, tokenStore: InMemoryTokenStore(), session: mock)
        let response = try await client.exchangePairingCode(
            baseURL: URL(string: "https://looper.example.com")!,
            request: PairExchangeRequest(code: "PAIR-0001", deviceName: "iPhone 16 Pro", osVersion: "18.2", appVersion: "1.0.0")
        )
        #expect(response.deviceId == "dev-112233445566")
        #expect(response.deviceToken == "looper_dev_tokenxyz")
        #expect(response.scope == .full)
        #expect(response.serverName == "Studio Mac")
    }

    @Test("Fetches bootstrap snapshot with Bearer token and decodes active tasks, gates, and client requests")
    func fetchBootstrap() async throws {
        let (profile, store) = try makeProfileAndStore(token: "looper_dev_abc999")
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.httpMethod == "GET")
                #expect(request.url?.path == "/api/mobile/bootstrap")
                #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer looper_dev_abc999")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: """
                    {
                      "status": "ok",
                      "result": {
                        "server_version": "0.18.0",
                        "event_seq": "epoch1:42",
                        "active_tasks": [
                          {
                            "task_id": "t-101",
                            "name": "Review PR #420",
                            "status": "running",
                            "group": "in_progress",
                            "phase": "Running tests",
                            "completed_steps": 3,
                            "total_steps": 5
                          }
                        ],
                        "pending_gates": [
                          {
                            "task_id": "t-101",
                            "task_name": "Review PR #420",
                            "step": "deploy-gate",
                            "topic": "Approve production rollout",
                            "findings": "All 120 checks passed.",
                            "state": "waiting",
                            "waiting_on": "user"
                          }
                        ],
                        "pending_client_requests": [
                          {
                            "request_id": "cr-00112233445566778899aabb",
                            "client": {"id": "cli-1", "name": "CI Bot"},
                            "operation": "task_create",
                            "state": "pending",
                            "created_at": "2026-12-12T08:00:00Z",
                            "expires_at": "2026-12-12T08:15:00Z",
                            "shown": ["Create task for release cut"]
                          }
                        ],
                        "unread_attention": 2,
                        "managers_count": 3,
                        "routing_mode": "global"
                      }
                    }
                    """
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        let snapshot = try await client.fetchBootstrap()

        #expect(snapshot.serverVersion == "0.18.0")
        #expect(snapshot.eventSeq == "epoch1:42")
        #expect(snapshot.activeTasks.count == 1)
        #expect(snapshot.activeTasks[0].progressFraction == 0.6)
        #expect(snapshot.pendingGates.count == 1)
        #expect(snapshot.pendingGates[0].id == "t-101:deploy-gate")
        #expect(snapshot.pendingClientRequests.count == 1)
        #expect(snapshot.unreadAttention == 2)
        #expect(snapshot.managersCount == 3)
        #expect(snapshot.routingMode == "global")
    }

    @Test("Replies to Gate via /api/v1/ops/gates/reply")
    func replyGate() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.path == "/api/v1/ops/gates/reply")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "t-101")
                #expect(body?["gate"] as? String == "deploy-gate")
                #expect(body?["text"] as? String == "Approved, go ahead")
                #expect(body?["option"] as? String == "approve")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"t-101","delivered":"woke_planner"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        let reply = try await client.replyGate(
            taskId: "t-101",
            gate: "deploy-gate",
            text: "Approved, go ahead",
            agendaItem: nil,
            option: "approve"
        )
        #expect(reply.taskId == "t-101")
        #expect(reply.delivered == "woke_planner")
    }

    @Test("Confirms client request seamlessly across two-step 202 needs_confirmation and declines cleanly")
    func confirmAndDeclineClientRequests() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.path == "/api/v1/client_requests/confirm")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 202,
                    json: #"{"status":"needs_confirmation","confirmation_id":"c-1234567890ab","expires_in_seconds":300,"impact":"Apply request"}"#
                )
            },
            { request in
                #expect(request.url?.path == "/api/v1/confirm")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["confirmation_id"] as? String == "c-1234567890ab")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"request_id":"cr-00112233445566778899aabb","state":"applied"}}"#
                )
            },
            { request in
                #expect(request.url?.path == "/api/v1/client_requests/decline")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["reason"] as? String == "Not now")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"request_id":"cr-00112233445566778899ccdd","state":"declined"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        let confirmed = try await client.confirmClientRequest(requestId: "cr-00112233445566778899aabb")
        #expect(confirmed.state == "applied")

        let declined = try await client.declineClientRequest(
            requestId: "cr-00112233445566778899ccdd",
            reason: "Not now"
        )
        #expect(declined.state == "declined")
    }

    @Test("Handles 401 revoked token by firing onUnauthorized and throwing .unauthorized")
    func handles401Revoked() async throws {
        let (profile, store) = try makeProfileAndStore()
        let recorder = FlagRecorder()
        let mock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 401,
                    json: #"{"status":"error","error":{"code":"unauthorized","message":"device revoked"}}"#
                )
            },
        ])

        let client = LooperAPIClient(
            profile: profile,
            tokenStore: store,
            session: mock,
            onUnauthorized: { await recorder.record() }
        )

        await #expect(throws: LooperAPIError.unauthorized) {
            _ = try await client.fetchBootstrap()
        }
        #expect(await recorder.triggeredCount == 1)
    }

    @Test("Handles 403 device_read_only and 403 https_required explicitly")
    func handles403TypedErrors() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"status":"error","error":{"code":"device_read_only","message":"Read-only device cannot reply"}}"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"status":"error","error":{"code":"https_required","message":"HTTPS required"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        await #expect(throws: LooperAPIError.deviceReadOnly("Read-only device cannot reply")) {
            _ = try await client.replyGate(taskId: "t-1", gate: "g-1", text: "yes", agendaItem: nil, option: nil)
        }
        await #expect(throws: LooperAPIError.httpsRequired("HTTPS required")) {
            _ = try await client.fetchBootstrap()
        }
    }

    @Test("Multi-endpoint failover falls back to alternate URL on network error")
    func multiEndpointFailoverOnNetworkError() async throws {
        let profile = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://tunnel.example.com")!,
            alternateURLs: [URL(string: "https://work-mac.tailnet.ts.net")!],
            deviceId: "dev-multi01"
        )
        let store = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_multi01"])

        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.host == "tunnel.example.com")
                #expect(request.url?.path == "/api/mobile/ping")
                throw URLError(.cannotConnectToHost)
            },
            { request in
                #expect(request.url?.host == "work-mac.tailnet.ts.net")
                #expect(request.url?.path == "/api/mobile/ping")
                #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer looper_dev_multi01")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"ok":true}"#
                )
            },
            { request in
                #expect(request.url?.host == "work-mac.tailnet.ts.net")
                #expect(request.url?.path == "/api/mobile/bootstrap")
                #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer looper_dev_multi01")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"server_version":"0.18.0","event_seq":"ts:12"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        let resolved = try await client.resolveReachableEndpoint(for: profile)

        #expect(resolved.url.absoluteString == "https://work-mac.tailnet.ts.net")
        #expect(resolved.snapshot.eventSeq == "ts:12")
        #expect(mock.requests.count == 3)
    }

    @Test("Multi-endpoint failover stops immediately on 401 unauthorized without trying alternates")
    func multiEndpointFailoverDoesNotSwallow401() async throws {
        let profile = try ServerProfile(
            name: "Work Mac",
            baseURL: URL(string: "https://tunnel.example.com")!,
            alternateURLs: [URL(string: "https://work-mac.tailnet.ts.net")!],
            deviceId: "dev-multi02"
        )
        let store = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_revoked"])

        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.host == "tunnel.example.com")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 401,
                    json: #"{"status":"error","error":{"code":"unauthorized","message":"revoked"}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        await #expect(throws: LooperAPIError.unauthorized) {
            _ = try await client.resolveReachableEndpoint(for: profile)
        }
        #expect(mock.requests.count == 1)
    }

    @Test("Matches live /api/mobile wire schema for pair/exchange, bootstrap, and push_token")
    func matchesLiveMobileWireSchema() async throws {
        let pairBody = try JSONEncoder().encode(
            PairExchangeRequest(code: "ABCDEF", deviceName: "iPhone 16 Pro", platform: "ios", osVersion: "27.2", appVersion: "1.0")
        )
        let pairJSON = try #require(JSONSerialization.jsonObject(with: pairBody) as? [String: Any])
        #expect(pairJSON["code"] as? String == "ABCDEF")
        #expect(pairJSON["name"] as? String == "iPhone 16 Pro")
        #expect(pairJSON["device_name"] == nil)

        let pushBody = try JSONEncoder().encode(
            PushTokenRegistration(pushProvider: .apns, pushToken: "deadbeef", taskId: "task-42", liveActivityToken: "live-tok")
        )
        let pushJSON = try #require(JSONSerialization.jsonObject(with: pushBody) as? [String: Any])
        let liveTokens = try #require(pushJSON["live_activity_tokens"] as? [String: String])
        #expect(liveTokens["task-42"] == "live-tok")

        let liveBootstrapJSON = #"""
        {
          "server_version": "2.15.80",
          "server_name": "looper-host",
          "device_id": "dev-abc123",
          "event_seq": "epoch1:7",
          "active_tasks": [
            {"task_id": "task-1", "name": "Build iOS", "status": "running", "group": "in_progress"}
          ],
          "pending_gates": [
            {"task_id": "task-1", "step_id": "s1", "step_key": "review", "gate_id": "g-1", "topic": "Approve PR", "waiting_on": "user"}
          ],
          "pending_client_requests": [
            {"request_id": "req-1", "client_name": "CLI Bot", "operation_id": "tasks.configure", "created_at": "2026-12-12T00:00:00Z", "expires_at": "2026-12-12T01:00:00Z"}
          ],
          "unread_attention": {"enabled": true, "total": 3, "counts": {"gates": 1}},
          "managers_count": 6,
          "routing_mode": "global"
        }
        """#
        let snapshot = try JSONDecoder().decode(BootstrapSnapshot.self, from: Data(liveBootstrapJSON.utf8))
        #expect(snapshot.serverVersion == "2.15.80")
        #expect(snapshot.unreadAttention == 3)
        #expect(snapshot.pendingGates.first?.id == "g-1")
        #expect(snapshot.pendingGates.first?.step == "review")
        #expect(snapshot.pendingClientRequests.first?.client.name == "CLI Bot")
        #expect(snapshot.pendingClientRequests.first?.operation == "tasks.configure")
    }

    @Test("Decodes integer BIGSERIAL gate_id and TaskSummary awaiting_budget, nested cost, and progress.first")
    func decodesIntegerGateIdAndTaskDetailShapes() throws {
        let bootstrapJSON = #"""
        {
          "server_version": "2.15.80",
          "device_id": "dev-intgate",
          "device_scope": "read_only",
          "event_seq": "epoch1:12",
          "active_tasks": [
            {
              "task_id": "task-budget-1",
              "name": "Refactor Billing",
              "status": "awaiting_budget",
              "group": "needs_you",
              "phase": "awaiting_budget",
              "project_name": "Billing Core",
              "cost": {"cost_usd": 4.75, "runs": 3},
              "progress": [
                {"done": "Analyzed schema", "now": "Waiting for budget", "next": "Apply migration", "risks": "", "estimate": "10m", "at": "2026-12-14T09:00:00Z"},
                {"done": "Started", "now": "Reading files", "next": "", "risks": "", "estimate": "", "at": "2026-12-14T08:00:00Z"}
              ]
            }
          ],
          "pending_gates": [
            {
              "task_id": "task-budget-1",
              "task_name": "Refactor Billing",
              "step_id": "step-9",
              "step_key": "budget-review",
              "gate_id": 42,
              "topic": "Approve extra budget",
              "findings": "Spent $4.75 of $5.00 cap.",
              "agenda": [{"id": "q1", "question": "Raise cap?", "status": "open", "options": ["$10", "Stop"]}],
              "state": "open",
              "waiting_on": "user"
            }
          ],
          "pending_client_requests": [],
          "unread_attention": {"total": 1}
        }
        """#
        let snapshot = try JSONDecoder().decode(BootstrapSnapshot.self, from: Data(bootstrapJSON.utf8))
        #expect(snapshot.deviceScope == .readOnly)

        let gate = try #require(snapshot.pendingGates.first)
        #expect(gate.id == "42")
        #expect(gate.step == "budget-review")
        #expect(gate.taskName == "Refactor Billing")
        #expect(gate.findings == "Spent $4.75 of $5.00 cap.")
        #expect(gate.agenda.count == 1)

        let task = try #require(snapshot.activeTasks.first)
        #expect(task.hasCostHold == true)
        #expect(task.costUsd == 4.75)
        #expect(task.projectName == "Billing Core")
        #expect(task.latestProgress?.contains("Now: Waiting for budget") == true)
        #expect(task.latestProgress?.contains("Done: Analyzed schema") == true)
        #expect(snapshot.costHoldTasks.count == 1)
    }

    @Test("Maps flat /api/mobile errors, v1 details.reason 403 errors, and 401 invalid_pairing_code accurately")
    func mapsFlatAndV1ReasonErrorsAndPairingCode401() async throws {
        let (profile, store) = try makeProfileAndStore()
        let recorder = FlagRecorder()
        let mock = MockURLSession(handlers: [
            // 1) /api/mobile/pair/exchange 401 invalid_pairing_code -> .invalidPairingCode (NOT .unauthorized, no onUnauthorized).
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 401,
                    json: #"{"error":"invalid_pairing_code"}"#
                )
            },
            // 2) /api/mobile/bootstrap flat 403 {"error":"https_required"} -> .httpsRequired.
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"error":"https_required"}"#
                )
            },
            // 3) /api/v1/* 403 with details.reason = https_required -> .httpsRequired.
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"status":"error","error":{"code":"forbidden","message":"https_required: remote mobile device tokens require HTTPS","details":{"reason":"https_required"}}}"#
                )
            },
            // 4) /api/v1/* 403 with details.reason = device_read_only -> .deviceReadOnly.
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"status":"error","error":{"code":"forbidden","message":"device_read_only: this mobile device has read-only access","details":{"reason":"device_read_only"}}}"#
                )
            },
        ])

        let client = LooperAPIClient(
            profile: profile,
            tokenStore: store,
            session: mock,
            onUnauthorized: { await recorder.record() }
        )

        await #expect(throws: LooperAPIError.invalidPairingCode("")) {
            _ = try await client.exchangePairingCode(
                baseURL: URL(string: "https://looper.example.com")!,
                request: PairExchangeRequest(code: "EXPIRED", deviceName: "iPhone")
            )
        }
        #expect(await recorder.triggeredCount == 0)

        await #expect(throws: LooperAPIError.httpsRequired("")) {
            _ = try await client.fetchBootstrap()
        }

        await #expect(throws: LooperAPIError.httpsRequired("https_required: remote mobile device tokens require HTTPS")) {
            _ = try await client.fetchHealth()
        }

        await #expect(throws: LooperAPIError.deviceReadOnly("device_read_only: this mobile device has read-only access")) {
            _ = try await client.replyGate(taskId: "t-1", gate: "g-1", text: "ok", agendaItem: nil, option: nil)
        }
    }

    @Test("Exposes real envelope decoding error when top-level JSON contains status instead of masking with fallback")
    func exposesEnvelopeDecodingError() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 200,
                    json: #"{"status":"ok","result":{"task_id":12345}}"#
                )
            },
        ])
        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        do {
            _ = try await client.fetchTaskDetail(taskId: "t-1")
            Issue.record("Expected decodingError to be thrown")
        } catch let LooperAPIError.decodingError(detail) {
            #expect(detail.contains("task_id") || detail.contains("typeMismatch"))
        } catch {
            Issue.record("Expected LooperAPIError.decodingError, got \(error)")
        }
    }

    @Test("resolveReachableEndpoint falls back to /api/mobile/bootstrap when older server returns 404 on /api/mobile/ping")
    func ping404FallsBackToBootstrap() async throws {
        let profile = try ServerProfile(
            name: "Legacy Mac",
            baseURL: URL(string: "https://legacy.example.com")!,
            alternateURLs: [URL(string: "https://backup.example.com")!],
            deviceId: "dev-legacy-ping"
        )
        let store = InMemoryTokenStore(initial: [profile.tokenKey: "looper_dev_legacyping"])
        let mock = MockURLSession(handlers: [
            { request in
                #expect(request.url?.host == "legacy.example.com")
                #expect(request.url?.path == "/api/mobile/ping")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"error":"not_found"}"#
                )
            },
            { request in
                #expect(request.url?.host == "legacy.example.com")
                #expect(request.url?.path == "/api/mobile/bootstrap")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"server_version":"2.15.0","event_seq":"legacy:9"}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)
        let resolved = try await client.resolveReachableEndpoint(for: profile)
        #expect(resolved.url.absoluteString == "https://legacy.example.com")
        #expect(resolved.snapshot.eventSeq == "legacy:9")
        // Should not fetch /api/mobile/bootstrap a second time after the 404 fallback already returned it.
        #expect(mock.requests.count == 2)
    }

    @Test("Maps private_lan_http_disabled to dedicated actionable error message and routes controlTask to /api/v1/ops/task_control/")
    func mapsPrivateLanHttpDisabledAndControlTaskPath() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. Flat /api/mobile 403 private_lan_http_disabled
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"error":"private_lan_http_disabled"}"#
                )
            },
            // 2. /api/v1 envelope 403 with details.reason = private_lan_http_disabled
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 403,
                    json: #"{"status":"error","error":{"code":"forbidden","message":"blocked","details":{"reason":"private_lan_http_disabled"}}}"#
                )
            },
            // 3. controlTask -> /api/v1/ops/task_control/restart
            { request in
                #expect(request.httpMethod == "POST")
                #expect(request.url?.path == "/api/v1/ops/task_control/restart")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "task-77")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{}}"#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        let expectedMessage = "Plaintext LAN HTTP is disabled on your Looper host. Enable 'Allow Private LAN HTTP' in Settings → Mobile Devices, or enable self-signed TLS."
        do {
            _ = try await client.fetchBootstrap()
            Issue.record("Expected privateLanHttpDisabled")
        } catch let error as LooperAPIError {
            #expect(error == .privateLanHttpDisabled)
            #expect(error.localizedDescription == expectedMessage)
        }

        do {
            _ = try await client.fetchHealth()
            Issue.record("Expected privateLanHttpDisabled")
        } catch let error as LooperAPIError {
            #expect(error == .privateLanHttpDisabled)
            #expect(error.localizedDescription == expectedMessage)
        }

        try await client.controlTask(taskId: "task-77", action: "restart")
    }

    @Test("mapManagerReplyEvent handles system.event and task.event refused/error payloads visibly")
    func mapsSystemAndTaskReplyEvents() {
        let refusedSystem = SSEEvent(
            event: "system.event",
            data: #"{"kind":"refused","message":"Repository policy refused this turn."}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(refusedSystem)
                == .final(text: "Repository policy refused this turn.", outcome: "refused")
        )

        let errorSystem = SSEEvent(
            event: "system.event",
            data: #"{"type":"error","error":"Provider quota exhausted"}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(errorSystem)
                == .final(text: "Provider quota exhausted", outcome: "error")
        )

        let refusedTask = SSEEvent(
            event: "task.event",
            data: #"{"kind":"refused","reason":"Sandbox unavailable"}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(refusedTask)
                == .final(text: "Sandbox unavailable", outcome: "refused")
        )

        let errorTask = SSEEvent(
            event: "task.event",
            data: #"{"kind":"error","message":"Worker exited with status 1"}"#
        )
        #expect(
            LooperAPIClient.mapManagerReplyEvent(errorTask)
                == .phase(label: "Worker exited with status 1", activity: "error", tool: nil)
        )
    }
}
