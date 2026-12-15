import Foundation
import Testing
@testable import LooperKit

@Suite("M4 Interactive Lock-Screen Approvals, Share Handoff & Ops Monitor")
struct M4FeaturesTests {
    private func makeProfileAndStore(
        deviceId: String = "dev-m4device01",
        scope: DeviceScope = .full,
        token: String = "looper_dev_m4token"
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

    // MARK: - 1. Interactive APNs Category/Action Parsing & Background Routing

    @Test("Parses GATE_DECISION and DESKTOP_APPROVAL interactive actions from APNs userInfo")
    func interactiveNotificationActionParsing() {
        let gateWithTaskAndStep: [AnyHashable: Any] = [
            "aps": ["category": NotificationCategoryID.gateDecision],
            "looper": [
                "device_id": "dev-work-1",
                "event_kind": "gate_opened",
                "entity_id": "gate-101",
                "task_id": "t-42",
                "step_key": "deploy-prod",
            ],
        ]
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.approveGate,
                userInfo: gateWithTaskAndStep
            ) == .approveGate(taskId: "t-42", gate: "deploy-prod", deviceId: "dev-work-1", entityId: "gate-101")
        )
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.rejectGate,
                userInfo: gateWithTaskAndStep
            ) == .rejectGate(taskId: "t-42", gate: "deploy-prod", deviceId: "dev-work-1", entityId: "gate-101")
        )

        // Fallback parsing when task_id/step_key are encoded inside entity_id ("taskId:stepKey").
        let gateColonEntity: [AnyHashable: Any] = [
            "looper": [
                "device_id": "dev-work-2",
                "event_kind": "gate_opened",
                "entity_id": "t-99:schema-review",
            ],
        ]
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.approveGate,
                userInfo: gateColonEntity
            ) == .approveGate(taskId: "t-99", gate: "schema-review", deviceId: "dev-work-2", entityId: "t-99:schema-review")
        )

        let desktopActionPayload: [AnyHashable: Any] = [
            "aps": ["category": NotificationCategoryID.desktopApproval],
            "looper": [
                "device_id": "dev-desk-1",
                "event_kind": "desktop_approval",
                "entity_id": "dc-888",
                "action_kind": "action",
                "binding_hash": "bh-abc",
            ],
        ]
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.approveDesktopOnce,
                userInfo: desktopActionPayload
            ) == .approveDesktopOnce(id: "dc-888", kind: "action", bindingHash: "bh-abc", deviceId: "dev-desk-1")
        )
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.denyDesktop,
                userInfo: desktopActionPayload
            ) == .denyDesktop(id: "dc-888", kind: "action", bindingHash: "bh-abc", deviceId: "dev-desk-1")
        )

        // Non-decision or missing identifier payloads must return nil.
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.openInLooper,
                userInfo: gateWithTaskAndStep
            ) == nil
        )
        #expect(
            InteractiveNotificationDecision.parse(
                actionIdentifier: NotificationActionID.approveGate,
                userInfo: ["looper": ["event_kind": "gate_opened", "entity_id": "incomplete"]]
            ) == nil
        )
    }

    @Test("PushNotificationDecisionRouter executes authenticated background HTTP decisions for gates and desktop approvals")
    func backgroundDecisionRouterExecutesAuthenticatedCalls() async throws {
        let (workProfile, tokenStore) = try makeProfileAndStore(deviceId: "dev-work", token: "looper_dev_worktok")
        let homeProfile = try ServerProfile(
            name: "Home Mac",
            baseURL: URL(string: "https://home.example.com")!,
            deviceId: "dev-home",
            scope: .full
        )
        try tokenStore.save(token: "looper_dev_hometok", forKey: homeProfile.tokenKey)

        let profileStore = InMemoryServerProfileStore(profiles: [workProfile, homeProfile], activeId: workProfile.id)
        let mock = MockURLSession(handlers: [
            // 1. APPROVE_GATE routed to dev-home
            { request in
                #expect(request.url?.host == "home.example.com")
                #expect(request.url?.path == "/api/v1/ops/gates/reply")
                #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer looper_dev_hometok")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["task_id"] as? String == "t-77")
                #expect(body?["gate"] as? String == "release-gate")
                #expect(body?["option"] as? String == "approve")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"t-77","delivered":"ok"}}"#
                )
            },
            // 2. REJECT_GATE routed to dev-work
            { request in
                #expect(request.url?.host == "looper.example.com")
                #expect(request.url?.path == "/api/v1/ops/gates/reply")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["option"] as? String == "reject")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"task_id":"t-78","delivered":"ok"}}"#
                )
            },
            // 3. APPROVE_DESKTOP_ONCE routed to dev-work
            { request in
                #expect(request.url?.path == "/api/v1/browser/desktop_confirm")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["confirmation_id"] as? String == "dc-10")
                #expect(body?["decision"] as? String == "approve")
                #expect(body?["expected_binding_hash"] as? String == "hash-10")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"status":"approved","confirmed":true,"approved_by_operator":true}}"#
                )
            },
            // 4. DENY_DESKTOP (grant) routed to dev-home
            { request in
                #expect(request.url?.host == "home.example.com")
                #expect(request.url?.path == "/api/v1/browser/desktop_grant_decide")
                let body = try JSONSerialization.jsonObject(with: request.httpBody!) as? [String: Any]
                #expect(body?["grant_request_id"] as? String == "gr-22")
                #expect(body?["decision"] as? String == "reject")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"status":"rejected","approved_by_operator":false}}"#
                )
            },
        ])

        let router = PushNotificationDecisionRouter(
            profileStore: profileStore,
            tokenStore: tokenStore,
            clientFactory: { profile, store in
                LooperAPIClient(profile: profile, tokenStore: store, session: mock)
            }
        )

        let approveOutcome = await router.handleAction(
            actionIdentifier: NotificationActionID.approveGate,
            userInfo: [
                "looper": [
                    "device_id": "dev-home",
                    "event_kind": "gate_opened",
                    "entity_id": "t-77:release-gate",
                    "task_id": "t-77",
                    "step_key": "release-gate",
                ],
            ]
        )
        #expect(approveOutcome == .executed(.approveGate(taskId: "t-77", gate: "release-gate", deviceId: "dev-home", entityId: "t-77:release-gate")))

        let rejectOutcome = await router.handleAction(
            actionIdentifier: NotificationActionID.rejectGate,
            userInfo: [
                "looper": [
                    "device_id": "dev-work",
                    "event_kind": "gate_opened",
                    "entity_id": "t-78:merge-gate",
                ],
            ]
        )
        #expect(rejectOutcome == .executed(.rejectGate(taskId: "t-78", gate: "merge-gate", deviceId: "dev-work", entityId: "t-78:merge-gate")))

        let desktopApproveOutcome = await router.handleAction(
            actionIdentifier: NotificationActionID.approveDesktopOnce,
            userInfo: [
                "looper": [
                    "device_id": "dev-work",
                    "event_kind": "desktop_approval",
                    "entity_id": "dc-10",
                    "action_kind": "action",
                    "binding_hash": "hash-10",
                ],
            ]
        )
        #expect(desktopApproveOutcome == .executed(.approveDesktopOnce(id: "dc-10", kind: "action", bindingHash: "hash-10", deviceId: "dev-work")))

        let desktopDenyOutcome = await router.handleAction(
            actionIdentifier: NotificationActionID.denyDesktop,
            userInfo: [
                "looper": [
                    "device_id": "dev-home",
                    "event_kind": "desktop_approval",
                    "entity_id": "gr-22",
                    "action_kind": "grant",
                ],
            ]
        )
        #expect(desktopDenyOutcome == .executed(.denyDesktop(id: "gr-22", kind: "grant", bindingHash: nil, deviceId: "dev-home")))
    }

    @Test("PushNotificationDecisionRouter blocks read-only devices and unknown device_id targets")
    func backgroundDecisionRouterGuardsReadOnlyAndUnknownServers() async throws {
        let (readOnlyProfile, tokenStore) = try makeProfileAndStore(deviceId: "dev-ro", scope: .readOnly)
        let profileStore = InMemoryServerProfileStore(profiles: [readOnlyProfile], activeId: readOnlyProfile.id)
        let router = PushNotificationDecisionRouter(profileStore: profileStore, tokenStore: tokenStore)

        let readOnlyResult = await router.execute(.approveGate(taskId: "t-1", gate: "g-1", deviceId: "dev-ro", entityId: "t-1:g-1"))
        #expect(readOnlyResult == .skippedReadOnlyDevice)

        let unknownServerResult = await router.execute(.denyDesktop(id: "dc-1", kind: "action", bindingHash: nil, deviceId: "dev-missing"))
        #expect(unknownServerResult == .skippedNoMatchingServer)

        let dismissRoute = PushNotificationRoute.parse(userInfo: [
            "aps": ["content-available": 1],
            "looper": [
                "device_id": "dev-ro",
                "event_kind": "dismiss",
                "dismiss_entity_id": "dc-42",
                "apns-collapse-id": "desktop:dc-42",
            ],
        ])
        #expect(dismissRoute?.collapseId == "desktop:dc-42")
        let candidateIds = PushNotificationDecisionRouter.dismissCandidateIdentifiers(
            forEntityId: "dc-42",
            collapseId: dismissRoute?.collapseId
        )
        #expect(candidateIds.contains("dc-42"))
        #expect(candidateIds.contains("desktop:dc-42"))
    }

    // MARK: - 2. Share Extension Deeplink Handoff

    @Test("IncomingSharePayload builds and parses looper://share URLs and stages Manager draft")
    @MainActor
    func shareDeeplinkParsingAndStoreHandoff() throws {
        let built = try #require(
            IncomingSharePayload.buildDeeplinkURL(
                text: "Please summarize this PR",
                url: "https://github.com/example/looper/pull/42"
            )
        )
        #expect(built.scheme == "looper")
        #expect(built.host == "share")

        let parsed = try #require(IncomingSharePayload.parse(url: built))
        #expect(parsed.text == "Please summarize this PR")
        #expect(parsed.url?.absoluteString == "https://github.com/example/looper/pull/42")
        #expect(parsed.composedDraft == "Please summarize this PR\nhttps://github.com/example/looper/pull/42")

        // Non-share URLs are ignored cleanly.
        #expect(IncomingSharePayload.parse(url: URL(string: "looper://pair?url=https://a.example&code=abcd")!) == nil)

        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let store = LooperStore(tokenStore: tokenStore, profileStore: profileStore)
        store.selectedTab = .servers

        let handled = store.handleShareURL(built)
        #expect(handled == true)
        #expect(store.selectedTab == .managerChat)
        #expect(store.pendingSharedDraft == "Please summarize this PR\nhttps://github.com/example/looper/pull/42")
    }

    // MARK: - 3. Provider Pool, Schedules & Webhooks Ops Monitor APIs

    @Test("listProviderPool, listSchedules (with admin fallback), and listWebhooks decode /api/v1 contracts")
    func opsMonitorAPIsDecodeAndFallback() async throws {
        let (profile, store) = try makeProfileAndStore()
        let mock = MockURLSession(handlers: [
            // 1. provider_pool/list
            { request in
                #expect(request.url?.path == "/api/v1/provider_pool/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "accounts": [
                          {
                            "account_id": "acct-primary",
                            "provider_id": "anthropic",
                            "runtime_type": "claude-code",
                            "label": "Work Claude",
                            "email_hint": "dev@***",
                            "auth_slot": "default",
                            "status": "active",
                            "priority": 10,
                            "last_used_at": "2026-12-15T04:00:00Z",
                            "last_quota_polled_at": "2026-12-15T04:10:00Z",
                            "last_error": "",
                            "created_at": "2026-12-01T00:00:00Z",
                            "cooldowns": [],
                            "windows": [
                              {
                                "window_name": "5h",
                                "quota_group": "all",
                                "status": "warning",
                                "utilization": 0.82,
                                "resets_at": "2026-12-15T06:00:00Z",
                                "window_minutes": 300,
                                "source": "oauth",
                                "observed_at": "2026-12-15T04:10:00Z"
                              }
                            ]
                          },
                          {
                            "account_id": "acct-backup",
                            "provider_id": "anthropic",
                            "runtime_type": "claude-code",
                            "label": "Backup Claude",
                            "email_hint": "bak@***",
                            "auth_slot": "default",
                            "status": "active",
                            "priority": 20,
                            "last_error": "rate_limited",
                            "cooldowns": [
                              {
                                "quota_group": "all",
                                "reason": "429 rate limit",
                                "cooldown_until": "2026-12-15T05:30:00Z",
                                "until_known": true,
                                "backoff_step": 2
                              }
                            ],
                            "windows": []
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 2. schedules/list direct
            { request in
                #expect(request.url?.path == "/api/v1/schedules/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "schedules": [
                          {
                            "schedule_id": "sch-morning",
                            "name": "Morning CI Sweep",
                            "project_id": "proj-1",
                            "project_name": "looper",
                            "kind": "agent",
                            "cron": "0 9 * * 1-5",
                            "timezone": "UTC",
                            "description": "Summarize overnight failures",
                            "enabled": true,
                            "next_fire_at": "2026-12-16T09:00:00Z",
                            "consecutive_failures": 0,
                            "spent_today_usd": 0.35,
                            "daily_budget_usd": 2.0,
                            "last_run": {
                              "run_id": "run-1",
                              "status": "succeeded",
                              "trigger": "cron",
                              "fired_at": "2026-12-15T09:00:00Z",
                              "cost_usd": 0.35
                            }
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 3. schedules/list 404 -> schedule_admin/list fallback
            { request in
                #expect(request.url?.path == "/api/v1/schedules/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    statusCode: 404,
                    json: #"{"status":"error","error":{"code":"not_found","message":"unknown route"}}"#
                )
            },
            { request in
                #expect(request.url?.path == "/api/v1/schedule_admin/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "schedules": [
                          {
                            "schedule_id": "sch-nightly",
                            "name": "Nightly Audit",
                            "project": "core",
                            "kind": "command",
                            "cron": "0 2 * * *",
                            "timezone": "UTC",
                            "enabled": false,
                            "consecutive_failures": 2
                          }
                        ]
                      }
                    }
                    """#
                )
            },
            // 4. webhooks/list
            { request in
                #expect(request.url?.path == "/api/v1/webhooks/list")
                return MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"""
                    {
                      "status": "ok",
                      "result": {
                        "webhooks": [
                          {
                            "webhook_id": "wh-github",
                            "name": "GitHub PR Events",
                            "enabled": true,
                            "secret_hint": "whsec_***9a",
                            "signature_header": "X-Hub-Signature-256",
                            "target_kind": "manager",
                            "target_manager_id": "manager",
                            "target_project_id": null,
                            "endpoint_path": "/api/webhooks/wh-github"
                          }
                        ]
                      }
                    }
                    """#
                )
            },
        ])

        let client = LooperAPIClient(profile: profile, tokenStore: store, session: mock)

        let pool = try await client.listProviderPool()
        #expect(pool.count == 2)
        #expect(pool[0].effectiveHealthLabel == "warning")
        #expect(pool[0].highestUtilization == 0.82)
        #expect(pool[1].isCoolingDown == true)
        #expect(pool[1].effectiveHealthLabel == "cooldown")
        #expect(pool[1].cooldowns.first?.backoffStep == 2)

        let schedulesDirect = try await client.listSchedules()
        #expect(schedulesDirect.count == 1)
        #expect(schedulesDirect[0].scheduleId == "sch-morning")
        #expect(schedulesDirect[0].lastRun?.status == "succeeded")

        let schedulesFallback = try await client.listSchedules()
        #expect(schedulesFallback.count == 1)
        #expect(schedulesFallback[0].scheduleId == "sch-nightly")
        #expect(schedulesFallback[0].projectName == "core")
        #expect(schedulesFallback[0].consecutiveFailures == 2)

        let webhooks = try await client.listWebhooks()
        #expect(webhooks.count == 1)
        #expect(webhooks[0].webhookId == "wh-github")
        #expect(webhooks[0].endpointPath == "/api/webhooks/wh-github")
        #expect(webhooks[0].secretHint == "whsec_***9a")
    }

    @Test("LooperStore.refreshOpsMonitor loads pool accounts, schedules, and webhooks into observable state")
    @MainActor
    func storeRefreshOpsMonitorPopulatesState() async throws {
        let (profile, tokenStore) = try makeProfileAndStore()
        let profileStore = InMemoryServerProfileStore(profiles: [profile], activeId: profile.id)
        let mock = MockURLSession(handlers: [
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"accounts":[{"account_id":"a-1","provider_id":"openai","runtime_type":"codex","label":"Codex Pool","status":"active","priority":100,"cooldowns":[],"windows":[]}]}}"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"schedules":[{"schedule_id":"s-1","name":"Daily Digest","cron":"0 8 * * *","timezone":"UTC","kind":"agent","enabled":true,"consecutive_failures":0}]}}"#
                )
            },
            { request in
                MockURLSession.jsonResponse(
                    url: request.url!,
                    json: #"{"status":"ok","result":{"webhooks":[{"webhook_id":"w-1","name":"Alert Hook","enabled":true,"secret_hint":"***12","signature_header":"X-Sig","target_kind":"manager","target_manager_id":"manager","endpoint_path":"/api/webhooks/w-1"}]}}"#
                )
            },
        ])

        let store = LooperStore(
            tokenStore: tokenStore,
            profileStore: profileStore,
            clientFactory: { prof, tok in
                LooperAPIClient(profile: prof, tokenStore: tok, session: mock)
            }
        )

        await store.refreshOpsMonitor()
        #expect(store.isLoadingOpsMonitor == false)
        #expect(store.opsMonitorErrorMessage == nil)
        #expect(store.providerPoolAccounts.count == 1)
        #expect(store.schedules.count == 1)
        #expect(store.webhooks.count == 1)
    }
}
